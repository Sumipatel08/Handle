"""Manager file operations from Mega_handler, using the Renamer request client."""
import asyncio
import hashlib
import os
import re

from Crypto.Cipher import AES
from Crypto.PublicKey import RSA
from mega import Mega
from mega.crypto import (
    a32_to_base64, a32_to_str, base64_to_a32, base64_url_decode, base64_url_encode,
    decrypt_attr, decrypt_key, encrypt_key,
)

from .client import MegaError
from .crypto import a32_to_b64, a32_to_bytes, b64_to_a32, b64url_decode, b64url_encode, bytes_to_a32

LINK_RE = re.compile(
    r"https?://(?:www\.)?mega\.(?:nz|co\.nz|io)/(?:file/[\w-]+#[\w-]+|folder/[\w-]+#[\w-]+|#![\w-]+![\w-]+|#F![\w-]+![\w-]+)(?![\w/#?!&=-])",
    re.I,
)


async def begin_signup(client, email, password, name):
    """Start a single MEGA signup; email verification is performed by the owner."""
    mk, ek, challenge = (bytes_to_a32(os.urandom(16)) for _ in range(3))
    check = a32_to_bytes(challenge) + a32_to_bytes(encrypt_key(challenge, mk))
    user, = await client.request([{
        "a": "up", "k": a32_to_b64(encrypt_key(mk, ek)), "ts": b64url_encode(check),
    }])
    result, = await client.request([{"a": "us", "user": user}])
    if not isinstance(result, dict) or "tsid" not in result or "k" not in result:
        raise ValueError("MEGA did not provide a signup session")
    key = decrypt_key(b64_to_a32(result["k"]), ek)
    tsid = b64url_decode(result["tsid"])
    if len(tsid) != 32 or a32_to_bytes(encrypt_key(bytes_to_a32(tsid[:16]), key)) != tsid[16:]:
        raise ValueError("MEGA signup session validation failed")
    client.sid = result["tsid"]
    await client.request([{"a": "ug"}])
    crv = os.urandom(16)
    salt = hashlib.sha256(b"mega.nz".ljust(200, b"P") + crv).digest()
    dk = await asyncio.to_thread(hashlib.pbkdf2_hmac, "sha512", password.encode(), salt, 100000, 32)
    await client.request([{
        "a": "uc2", "n": b64url_encode(name.encode()), "m": b64url_encode(email.encode()),
        "crv": b64url_encode(crv), "hak": b64url_encode(hashlib.sha256(dk[16:]).digest()[:16]),
        "k": a32_to_b64(encrypt_key(mk, bytes_to_a32(dk[:16]))), "v": 2,
    }])


def _mpi(n):
    return n.bit_length().to_bytes(2, "big") + n.to_bytes((n.bit_length() + 7) // 8, "big")


async def ensure_signup_keys(client):
    """Generate account keys only when MEGA reports that the new account lacks them."""
    info, = await client.request([{"a": "ug"}])
    if not isinstance(info, dict):
        raise ValueError("Invalid account response")
    if info.get("pubk"):
        return
    rsa = await asyncio.to_thread(RSA.generate, 2048)
    private = _mpi(rsa.p) + _mpi(rsa.q) + _mpi(rsa.d) + _mpi(rsa.u)
    private += os.urandom(-len(private) % 16)
    await client.request([{
        "a": "up", "pubk": b64url_encode(_mpi(rsa.n) + _mpi(rsa.e)),
        "privk": a32_to_b64(encrypt_key(bytes_to_a32(private), client.master_key)),
    }])


class SessionMega(Mega):
    """Use SDK node helpers without its HTTP transport, authentication or retries."""

    def __init__(self, client, loop):
        self.client = client
        self.loop = loop
        self.master_key = tuple(client.master_key)
        self.request_id = client.req_id
        self._trash_folder_node_id = None

    def api(self, commands, *, public_folder=None):
        result, = asyncio.run_coroutine_threadsafe(
            self.client.request(commands, public_folder=public_folder), self.loop
        ).result()
        if isinstance(result, int) and result < 0:
            raise MegaError(result)
        return result

    def _api_request(self, data):
        return self.api(data if isinstance(data, list) else [data])


async def run(client, fn, *args):
    session = SessionMega(client, asyncio.get_running_loop())
    work = asyncio.create_task(asyncio.to_thread(fn, session, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # Keep the account reserved until the worker stops using the session.
        await asyncio.gather(work, return_exceptions=True)
        raise


def _new_handle(res, dest):
    nodes = res.get("f", []) if isinstance(res, dict) else []
    top = [n for n in nodes if n.get("p") == dest] or nodes
    return top[0]["h"] if top else None


def storage(m):
    s = m.get_storage_space()
    return {"used": int(s["used"]), "total": int(s["total"])}


def is_folder_link(url):
    return "/folder/" in url or "#F!" in url


def parse_folder_link(url):
    m = re.search(r"/folder/([\w-]+)#([\w-]+)", url) or re.search(r"#F!([\w-]+)!([\w-]+)", url)
    if not m:
        raise ValueError("Folder link sahi nahi hai")
    return m.group(1), m.group(2)


def _name_key(k):
    return (k[0] ^ k[4], k[1] ^ k[5], k[2] ^ k[6], k[3] ^ k[7]) if len(k) == 8 else k


def public_folder_nodes(m, url):
    fh, fk = parse_folder_link(url)
    folder_key = base64_to_a32(fk)
    data = m.api([{"a": "f", "c": 1, "r": 1}], public_folder=fh)
    nodes = []
    for n in data["f"]:
        key = decrypt_key(base64_to_a32(n["k"].split("/")[0].split(":")[1]), folder_key)
        attrs = decrypt_attr(base64_url_decode(n["a"]), _name_key(key)) or {}
        nodes.append({**n, "key": key, "name": attrs.get("n", "?")})
    return nodes


def folder_link_info(m, url):
    return folder_info(public_folder_nodes(m, url))


def folder_info(nodes):
    if not nodes:
        raise ValueError("Empty MEGA folder response")
    ids = {n["h"] for n in nodes if n["t"] == 1}
    root = next((n for n in nodes if n["p"] not in ids), nodes[0])
    files = [n for n in nodes if n["t"] == 0]
    return {"name": root["name"], "size": sum(n.get("s", 0) for n in files), "files": len(files), "folders": len(ids)}


def import_folder_link(m, url, dest=None, nodes=None, require_root=False):
    if nodes is None:
        nodes = public_folder_nodes(m, url)
    ids = {n["h"] for n in nodes if n["t"] == 1}
    items = []
    for n in nodes:
        item = {"h": n["h"], "t": n["t"], "a": n["a"], "k": a32_to_base64(encrypt_key(n["key"], m.master_key))}
        if n["p"] in ids:
            item["p"] = n["p"]
        items.append(item)
    dest = dest or m._root_node_id()
    res = m._api_request({"a": "p", "t": dest, "n": items, "v": 3, "i": m.request_id, "sm": 1})
    if isinstance(res, int) and res < 0:
        raise ValueError(f"MEGA error {res}")
    if require_root:
        roots = [node["h"] for node in res.get("f", []) if node.get("p") == dest] if isinstance(res, dict) else []
        if len(roots) != 1:
            raise ValueError("MEGA did not return exactly one copied root folder")
        return roots[0]
    return _new_handle(res, dest)


def list_folder(m, handle=None):
    files = m.get_files()
    root = m._root_node_id()
    handle = handle or root
    if handle not in files or files[handle]["t"] not in (1, 2):
        raise ValueError("Folder is unavailable")
    node = files[handle]
    name = "Cloud Drive" if handle == root else node["a"]["n"]
    subs = sorted(
        [(h, f["a"]["n"]) for h, f in files.items() if f.get("t") == 1 and f.get("p") == handle and f.get("a")],
        key=lambda x: x[1].lower(),
    )
    file_list = sorted(
        [(h, f["a"]["n"]) for h, f in files.items() if f.get("t") == 0 and f.get("p") == handle and f.get("a")],
        key=lambda x: x[1].lower(),
    )
    file_count = len(file_list)
    parent = None if handle == root else node.get("p")
    return {"handle": handle, "name": name, "is_root": handle == root, "parent": parent, "folders": subs, "files": file_list, "file_count": file_count}


def search(m, query):
    files = m.get_files()
    root = m._root_node_id()
    q = query.lower()

    def path(h):
        parts = []
        h = files[h].get("p")
        while h in files and h != root:
            parts.append(files[h]["a"]["n"])
            h = files[h].get("p")
        return "/".join(["Cloud Drive"] + parts[::-1])

    def in_drive(h):
        while h in files:
            if h == root:
                return True
            h = files[h].get("p")
        return False

    out = [
        {"handle": h, "name": f["a"]["n"], "is_file": f["t"] == 0, "path": path(h)}
        for h, f in files.items()
        if f.get("t") in (0, 1) and f.get("a") and q in f["a"]["n"].lower() and in_drive(h)
    ]
    return sorted(out, key=lambda r: (r["is_file"], r["name"].lower()))


def node_info(m, handle):
    files = m.get_files()
    f = files[handle]
    return {"handle": handle, "name": f["a"]["n"], "is_file": f["t"] == 0, "size": f.get("s", 0), "parent": f.get("p")}


def is_under(m, node, ancestor):
    files = m.get_files()
    while node in files:
        if node == ancestor:
            return True
        node = files[node].get("p")
    return False


def delete_node(m, handle):
    m.move(handle, 4)


def move_node(m, handle, dest):
    if handle == dest:
        raise ValueError("Folder ko khud mein move nahi kar sakte")
    files = m.get_files()
    p = dest
    while p in files:
        if p == handle:
            raise ValueError("Folder ko uske andar wale folder mein move nahi kar sakte")
        p = files[p].get("p")
    if dest not in files or files[dest]["t"] not in (1, 2):
        raise ValueError("Destination folder is unavailable")
    m.move(handle, dest)


def share_link(m, handle, known_key=None):
    node = m.get_files()[handle]
    if node["t"] == 0:
        ph = m._api_request({"a": "l", "n": handle})
        return f"https://mega.nz/file/{ph}#{a32_to_base64(node['key'])}"
    if known_key:
        share_key = base64_url_decode(known_key)
    elif node.get("shared_folder_key"):
        share_key = a32_to_str(node["shared_folder_key"])
    else:
        share_key = os.urandom(16)
    mk = AES.new(a32_to_str(m.master_key), AES.MODE_ECB)
    enc_node_key = base64_url_encode(AES.new(share_key, AES.MODE_ECB).encrypt(a32_to_str(node["k"])))
    m._api_request([{
        "a": "s2", "n": handle, "s": [{"u": "EXP", "r": 0}], "i": m.request_id,
        "ok": base64_url_encode(mk.encrypt(share_key)), "ha": base64_url_encode(mk.encrypt(handle.encode() * 2)),
        "cr": [[handle], [handle], [0, 0, enc_node_key]],
    }])
    ph = m._api_request({"a": "l", "n": handle})
    return f"https://mega.nz/folder/{ph}#{base64_url_encode(share_key)}"


def mkdir(m, name, parent=None):
    parent = parent or m._root_node_id()
    data = m._mkdir(name=name, parent_node_id=parent)
    return data["f"][0]["h"]


def rename(m, handle, new_name):
    files = m.get_files()
    m.rename((handle, files[handle]), new_name)


def link_info(m, url):
    match = re.search(r"/file/([\w-]+)#([\w-]+)$|/#!([\w-]+)!([\w-]+)$", url, re.I)
    if not match:
        raise ValueError("Invalid MEGA file link")
    fh, fk = (part for part in match.groups() if part is not None)
    info = m.get_public_file_info(fh, fk)
    return {"handle": fh, "key": fk, "name": info["name"], "size": info["size"]}


def import_link(m, url, dest=None, info=None):
    if info is None:
        info = link_info(m, url)
    dest = dest or m._root_node_id()
    res = m.import_public_file(info["handle"], info["key"], dest_node={"h": dest}, dest_name=info["name"])
    return _new_handle(res, dest)
