import asyncio
import hashlib
import random
import string
from dataclasses import dataclass, field

import httpx

from .crypto import (
    a32_to_b64, a32_to_bytes, b64_to_a32, b64url_decode, b64url_encode, bytes_to_a32,
    decrypt_attr, decrypt_key, decrypt_rsa_sid, encrypt_attr, encrypt_key, prepare_key, solve_hashcash, stringhash,
)

API_URL = "https://g.api.mega.co.nz/cs"
ERRORS = {
    -2: "Invalid arguments", -3: "Server busy, try again", -4: "Rate limited", -9: "Not found / wrong email or password",
    -11: "Access denied", -15: "Session expired, please try again", -16: "Account blocked",
    -17: "Over quota", -26: "Two-factor code required",
}


class MegaError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(ERRORS.get(code, f"MEGA error {code}"))


@dataclass
class Node:
    h: str
    p: str
    t: int
    name: str
    attrs: dict
    key: list
    k4: list
    size: int = 0
    ts: int = 0

    @property
    def is_file(self):
        return self.t == 0


@dataclass
class Tree:
    nodes: dict = field(default_factory=dict)
    children: dict = field(default_factory=dict)
    root: str = ""

    def add(self, n):
        self.nodes[n.h] = n
        self.children.setdefault(n.p, []).append(n.h)

    def kids(self, h):
        return [self.nodes[c] for c in self.children.get(h, []) if c in self.nodes]

    def walk_files(self, h, recursive):
        for n in self.kids(h):
            if n.is_file:
                yield n
            elif recursive:
                yield from self.walk_files(n.h, True)

    def path(self, h):
        parts = []
        while h in self.nodes:
            parts.append(self.nodes[h].name)
            h = self.nodes[h].p
        return "/" + "/".join(reversed(parts))

    def resolve(self, cwd, path):
        cur = self.root if path.startswith("/") else cwd
        for part in [x for x in path.strip().split("/") if x and x != "."]:
            if part == "..":
                cur = self.nodes[cur].p if cur in self.nodes else self.root
                continue
            match = next((n for n in self.kids(cur) if not n.is_file and n.name == part), None)
            match = match or next((n for n in self.kids(cur) if not n.is_file and n.name.lower() == part.lower()), None)
            if not match:
                return None
            cur = match.h
        return cur


class MegaClient:
    def __init__(self, http: httpx.AsyncClient, sid=None, master_key=None, user_handle=None):
        self.http = http
        self.sid = sid
        self.master_key = master_key
        self.user_handle = user_handle
        self.seq = random.randint(0, 0xFFFFFFFF)
        self.req_id = "".join(random.choices(string.ascii_letters + string.digits, k=10))

    async def request(self, cmds, *, public_folder=None):
        headers = {"Content-Type": "application/json"}
        params = {"id": self.seq}
        self.seq += 1
        if public_folder is not None:
            params["n"] = public_folder
        elif self.sid:
            params["sid"] = self.sid
        try:
            r = await self.http.post(API_URL, params=params, json=cmds, headers=headers, timeout=90)
            if r.status_code == 402 and r.headers.get("X-Hashcash"):
                # Respond once to an explicit protocol challenge.
                headers["X-Hashcash"] = await asyncio.to_thread(solve_hashcash, r.headers["X-Hashcash"])
                r = await self.http.post(API_URL, params=params, json=cmds, headers=headers, timeout=90)
            if r.status_code != 200:
                raise MegaError(-4 if r.status_code == 429 else -11 if r.status_code in (401, 403) else -3)
            data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MegaError(-3) from exc
        if isinstance(data, int):
            raise MegaError(data)
        if not isinstance(data, list) or len(data) != len(cmds):
            raise MegaError(-3)
        for cmd, result in zip(cmds, data):
            if not isinstance(result, int) or result >= 0:
                continue
            # A missing or inaccessible node fails only that individual rename.
            if cmd["a"] == "a" and result in (-9, -11):
                continue
            raise MegaError(result)
        return data

    async def login(self, email, password, mfa=None):
        email = email.strip().lower()
        pre = (await self.request([{"a": "us0", "user": email}]))[0]
        if isinstance(pre, int):
            raise MegaError(pre)
        if pre.get("v") == 2:
            dk = hashlib.pbkdf2_hmac("sha512", password.encode(), b64url_decode(pre["s"]), 100000, 32)
            pw_key, uh = bytes_to_a32(dk[:16]), b64url_encode(dk[16:])
        else:
            pw_key = await asyncio.to_thread(prepare_key, bytes_to_a32(password.encode()))
            uh = await asyncio.to_thread(stringhash, email, pw_key)
        cmd = {"a": "us", "user": email, "uh": uh}
        if mfa:
            cmd["mfa"] = mfa
        resp = (await self.request([cmd]))[0]
        if isinstance(resp, int):
            raise MegaError(resp)
        self.master_key = decrypt_key(b64_to_a32(resp["k"]), pw_key)
        if "tsid" in resp:
            tsid = b64url_decode(resp["tsid"])
            check = a32_to_bytes(encrypt_key(bytes_to_a32(tsid[:16]), self.master_key))
            if check != tsid[-16:]:
                raise MegaError(-9)
            self.sid = resp["tsid"]
        else:
            privk = a32_to_bytes(decrypt_key(b64_to_a32(resp["privk"]), self.master_key))
            self.sid = decrypt_rsa_sid(privk, resp["csid"])
        self.user_handle = resp.get("u")
        if not self.user_handle:
            self.user_handle = (await self.request([{"a": "ug"}]))[0]["u"]

    async def account_info(self):
        res = (await self.request([{"a": "ug"}]))[0]
        return {"email": res.get("email"), "name": res.get("name")} if isinstance(res, dict) else {}

    async def fetch_tree(self):
        res = (await self.request([{"a": "f", "c": 1, "r": 1}]))[0]
        if isinstance(res, int):
            raise MegaError(res)
        tree = Tree()
        for n in res.get("f", []):
            t = n.get("t")
            if t == 2:
                tree.root = n["h"]
                tree.nodes[n["h"]] = Node(n["h"], "", 2, "", {}, [], [])
                continue
            if t not in (0, 1) or not n.get("k") or not n.get("a"):
                continue
            node = self._decode(n)
            if node:
                tree.add(node)
        tree.nodes.pop(tree.root, None)
        return tree

    def _decode(self, n):
        parts = dict(p.split(":", 1) for p in n["k"].split("/") if ":" in p)
        enc = parts.get(self.user_handle)
        if not enc:
            return None
        try:
            key = decrypt_key(b64_to_a32(enc), self.master_key)
        except ValueError:
            return None
        if n["t"] == 0:
            if len(key) < 8:
                return None
            k4 = [key[0] ^ key[4], key[1] ^ key[5], key[2] ^ key[6], key[3] ^ key[7]]
        else:
            k4 = key[:4]
        attrs = decrypt_attr(b64url_decode(n["a"]), k4)
        if not attrs or "n" not in attrs:
            return None
        return Node(n["h"], n.get("p", ""), n["t"], attrs["n"], attrs, key, k4, n.get("s", 0), n.get("ts", 0))

    def _rename_cmd(self, node, new_name):
        attrs = dict(node.attrs, n=new_name)
        return {
            "a": "a",
            "attr": b64url_encode(encrypt_attr(attrs, node.k4)),
            "key": a32_to_b64(encrypt_key(node.key, self.master_key)),
            "n": node.h,
            "i": self.req_id,
        }

    async def rename_many(self, items, batch=150, on_progress=None):
        """Send one batch at a time. Never replay an uncertain write."""
        ok, failed = [], 0
        for start in range(0, len(items), batch):
            chunk = items[start:start + batch]
            results = await self.request([self._rename_cmd(n, new) for n, new in chunk])
            for (node, new), result in zip(chunk, results):
                if result == 0:
                    node.name = new
                    node.attrs = dict(node.attrs, n=new)
                    ok.append((node, new))
                else:
                    failed += 1
            if on_progress:
                await on_progress(start + len(chunk), len(items))
            if start + len(chunk) < len(items):
                await asyncio.sleep(1)
        return ok, failed
