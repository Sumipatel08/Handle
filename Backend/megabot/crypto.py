import base64
import hashlib
import json
import math
import struct
import time

from Crypto.Cipher import AES

ZERO_IV = b"\0" * 16


def a32_to_bytes(a):
    return struct.pack(f">{len(a)}I", *a)


def bytes_to_a32(b):
    if len(b) % 4:
        b += b"\0" * (4 - len(b) % 4)
    return list(struct.unpack(f">{len(b) // 4}I", b))


def b64url_encode(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def b64url_decode(s):
    s = s.replace(",", "")
    s += "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s)


def a32_to_b64(a):
    return b64url_encode(a32_to_bytes(a))


def b64_to_a32(s):
    return bytes_to_a32(b64url_decode(s))


def encrypt_key(a, key):
    return bytes_to_a32(AES.new(a32_to_bytes(key), AES.MODE_ECB).encrypt(a32_to_bytes(a)))


def decrypt_key(a, key):
    return bytes_to_a32(AES.new(a32_to_bytes(key), AES.MODE_ECB).decrypt(a32_to_bytes(a)))


def prepare_key(arr):
    """Legacy (v1 account) password key derivation."""
    ciphers = []
    for j in range(0, len(arr), 4):
        chunk = (arr[j:j + 4] + [0, 0, 0, 0])[:4]
        ciphers.append(AES.new(a32_to_bytes(chunk), AES.MODE_ECB))
    pkey = a32_to_bytes([0x93C467E3, 0x7DB0C7A4, 0xD1BE3F81, 0x0152CB56])
    for _ in range(0x10000):
        for c in ciphers:
            pkey = c.encrypt(pkey)
    return bytes_to_a32(pkey)


def stringhash(text, aeskey):
    s32 = bytes_to_a32(text.encode())
    h32 = [0, 0, 0, 0]
    for i, v in enumerate(s32):
        h32[i % 4] ^= v
    cipher = AES.new(a32_to_bytes(aeskey), AES.MODE_ECB)
    hb = a32_to_bytes(h32)
    for _ in range(0x4000):
        hb = cipher.encrypt(hb)
    h = bytes_to_a32(hb)
    return a32_to_b64([h[0], h[2]])


def decrypt_attr(data, key):
    raw = AES.new(a32_to_bytes(key), AES.MODE_CBC, ZERO_IV).decrypt(data).rstrip(b"\0")
    if not raw.startswith(b'MEGA{"'):
        return None
    try:
        return json.loads(raw[4:].decode("utf-8", "ignore"))
    except ValueError:
        return None


def encrypt_attr(attr, key):
    data = b"MEGA" + json.dumps(attr, ensure_ascii=False, separators=(",", ":")).encode()
    if len(data) % 16:
        data += b"\0" * (16 - len(data) % 16)
    return AES.new(a32_to_bytes(key), AES.MODE_CBC, ZERO_IV).encrypt(data)


def solve_hashcash(challenge):
    """Solve MEGA's X-Hashcash proof-of-work ('1:easiness:ts:token') -> '1:token:prefix'."""
    _, easiness, _, token_b64 = challenge.split(":")
    easiness = int(easiness)
    token = b64url_decode(token_b64)[:48]
    threshold = min((((easiness & 63) << 1) + 1) << ((easiness >> 6) * 7 + 3), 0xFFFFFFFF)
    buf = bytearray(4) + token * 262144
    prefix = 0
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        buf[:4] = struct.pack("<I", prefix)
        if struct.unpack(">I", hashlib.sha256(buf).digest()[:4])[0] <= threshold:
            return f"1:{token_b64}:{b64url_encode(bytes(buf[:4]))}"
        prefix += 1
    raise ValueError("MEGA challenge timed out")


def mpi_to_int(b):
    return int.from_bytes(b[2:], "big")


def decrypt_rsa_sid(privk_bytes, csid):
    """Decrypt the session id with the user's RSA private key (p, q, d, u MPIs)."""
    parts = []
    data = privk_bytes
    for _ in range(4):
        bitlen = data[0] * 256 + data[1]
        n = math.ceil(bitlen / 8) + 2
        parts.append(mpi_to_int(data[:n]))
        data = data[n:]
    p, q, d, _u = parts
    c = mpi_to_int(b64url_decode(csid))
    m = pow(c, d, p * q)
    sid = m.to_bytes((m.bit_length() + 7) // 8, "big")
    return b64url_encode(sid[:43])
