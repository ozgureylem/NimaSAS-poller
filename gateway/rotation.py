"""Key rotation without sending the key (§10.5 as amended; operator 2026-11-30).

A typed key is an exposed key. A technician reads it off one screen and
types it into another, and on 2026-11-29 one reached a chat. So the key
typed at commissioning is PROVISIONAL: it lets a gateway say hello and do
one thing, which is replace it.

The link is authenticated and NOT encrypted: an HMAC proves who sent a
frame and hides nothing in it. A rotation that sent the new key would
publish it to anyone listening on the floor segment. So neither side sends
it. Each makes a one-time X25519 pair and sends only the public half; each
combines its private half with the other's public half and reaches the
same secret; that secret is mixed with the current key through HKDF to
give the new one. The server signs its public half with the pool-signing
key the gateway already holds, so someone who knows the current key and
sits in the path still cannot substitute a half of their own.

    who                                             learns the new key?
    listens on the segment, does not know A         no
    saw the typed key, has no network access        no
    saw the typed key AND records the exchange      no
    knows A and sits in the path                    no (signature)
    holds the pool-signing key, A, and the path     yes
    has the server                                  yes

This module is the arithmetic and the two byte strings both ends must
build identically. It opens no socket and stores nothing.

PURE PYTHON, like gateway/ed25519.py and for the same reason: the gateway
is a 32-bit Debian box whose only dependency is pyserial. One X25519
operation per rotation is a few milliseconds here; it is nowhere near the
SAS path. It is not constant-time, and does not need to be: the private
halves are used once, on a link an attacker cannot time to that precision,
and are discarded.
"""
from __future__ import annotations

import hashlib
import hmac
import os

KEY_BYTES = 32
ROTATION_ID_BYTES = 16
PREFIX = b"NIMASAS-ROTATE-v1\0"

# --- X25519 (RFC 7748 §5) -------------------------------------------------

_P = 2 ** 255 - 19
_A24 = 121665


def _clamp(k: bytes) -> int:
    if len(k) != KEY_BYTES:
        raise ValueError(f"an X25519 scalar is {KEY_BYTES} bytes, got {len(k)}")
    raw = bytearray(k)
    raw[0] &= 248
    raw[31] &= 127
    raw[31] |= 64
    return int.from_bytes(raw, "little")


def x25519(scalar: bytes, u: bytes) -> bytes:
    """scalar * u on Curve25519, as RFC 7748 writes it."""
    if len(u) != KEY_BYTES:
        raise ValueError(f"an X25519 point is {KEY_BYTES} bytes, got {len(u)}")
    k = _clamp(scalar)
    x1 = int.from_bytes(u, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in reversed(range(255)):
        bit = (k >> t) & 1
        swap ^= bit
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a, b = (x2 + z2) % _P, (x2 - z2) % _P
        aa, bb = a * a % _P, b * b % _P
        e = (aa - bb) % _P
        c, d = (x3 + z3) % _P, (x3 - z3) % _P
        da, cb = d * a % _P, c * b % _P
        x3 = (da + cb) ** 2 % _P
        z3 = x1 * (da - cb) ** 2 % _P
        x2 = aa * bb % _P
        z2 = e * (aa + _A24 * e) % _P
    if swap:
        x2, x3, z2, z3 = x3, x2, z3, z2
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(KEY_BYTES, "little")


BASE_POINT = (9).to_bytes(KEY_BYTES, "little")


def keypair(random=os.urandom) -> tuple[bytes, bytes]:
    """(private, public), for one use."""
    private = random(KEY_BYTES)
    return private, x25519(private, BASE_POINT)


def shared_secret(private: bytes, their_public: bytes) -> bytes:
    """The secret both ends reach. Raises on the all-zero result, which is
    what a low-order public half produces whatever the private half is --
    an attacker's way of making the "secret" a value they already know."""
    secret = x25519(private, their_public)
    if not any(secret):
        raise ValueError("the other side's public half is a low-order point")
    return secret


# --- HKDF-SHA256 (RFC 5869) -----------------------------------------------

def hkdf_sha256(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    if not 0 < length <= 255 * 32:
        raise ValueError(f"HKDF-SHA256 gives 1 to {255 * 32} bytes, not {length}")
    prk = hmac.new(salt or bytes(32), ikm, hashlib.sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]),
                         hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


# --- the two byte strings both ends must agree on, byte for byte ----------

def _named(client_id: str) -> bytes:
    cid = client_id.encode("utf-8")
    if not 1 <= len(cid) <= 24:
        raise ValueError("a client_id is 1 to 24 bytes")
    return PREFIX + bytes([len(cid)]) + cid


def signed_message(client_id: str, rotation_id: bytes, s_pub: bytes) -> bytes:
    """What the server signs with the pool-signing key.

    It starts with 'N'. A pool signature covers a message that starts with
    a two-byte client_id length, whose first byte is always zero. So one
    signature can never be presented as the other, although one key makes
    both.
    """
    if len(rotation_id) != ROTATION_ID_BYTES or len(s_pub) != KEY_BYTES:
        raise ValueError("rotation_id is 16 bytes and s_pub is 32")
    return _named(client_id) + rotation_id + s_pub


def derive_key(current_key: bytes, shared: bytes, client_id: str,
               rotation_id: bytes, s_pub: bytes, g_pub: bytes) -> bytes:
    """The new key. `current_key` is the salt, so the new key depends on
    the old one as well as on the exchange: a party that completes an
    exchange without knowing the current key derives something else, and
    is found out at the first frame."""
    if len(g_pub) != KEY_BYTES:
        raise ValueError("g_pub is 32 bytes")
    info = signed_message(client_id, rotation_id, s_pub) + g_pub
    return hkdf_sha256(current_key, shared, info, KEY_BYTES)
