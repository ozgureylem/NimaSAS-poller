"""The wire frame, and the order it must be checked in (spec §10.1, §10.3).

    [length: 4][version: 1][client_id: 24][message_type: 1][seq: 8]
    [JSON payload: n][HMAC tag: 16]

Every field outside the JSON exists so the server can route, authenticate
and reject a frame WITHOUT parsing the body. The spec is explicit about
why, and it is the whole security argument:

    "With client_id inside the body, the server cannot select a
     verification key without parsing the body, so an adversarially-nested
     payload reaches the parser before authentication can reject it."

So the processing order below is not an implementation detail that could be
rearranged for tidiness. It is the property. `decode` performs the steps in
the specified order and the tests assert the order, not just the outcome.

    1. read the 4-byte length; reject below 50 or above MAX_FRAME_SIZE,
       BEFORE allocating any body buffer
    2. read header fields by fixed byte offset; no parser invoked
    3. validate client_id encoding; look up its key. An unknown client_id
       is rejected and counted per SOURCE, never per client_id
    4. verify the HMAC over the length prefix, header and payload
    5. only on success: check seq against the last accepted value
    6. only on success: dispatch on message_type. An unrecognised value is
       rejected HERE, after verification, so the type space cannot be
       probed without a valid key
    7. only then: hand the JSON payload to the parser, with a depth cap

WHAT THIS MODULE IS NOT. There is no socket in it, no retry, no connection
state. A frame is bytes in and bytes out, which is what makes the order
above testable without a server at the other end.
"""

from __future__ import annotations

import hmac
import json
import socket
import struct
from dataclasses import dataclass
from hashlib import sha256
from typing import Callable

VERSION = 0x01

LENGTH_BYTES = 4
CLIENT_ID_BYTES = 24
SEQ_BYTES = 8
TAG_BYTES = 16

# version + client_id + message_type + seq. The length prefix is NOT part of
# this count -- the spec's "header fields total 34 bytes" counts what the
# length covers, and length covers everything after itself.
HEADER_BYTES = 1 + CLIENT_ID_BYTES + 1 + SEQ_BYTES
assert HEADER_BYTES == 34

# length counts header + payload + tag, so an empty payload is 50.
MIN_LENGTH = HEADER_BYTES + TAG_BYTES
assert MIN_LENGTH == 50

# §10.4 caps an EVENT_BATCH at 25 records or 64 KB, "whichever is reached
# first", and says MAX_FRAME_SIZE "must sit above this with headroom".
# 128 KiB is double the batch bound: enough that a legal batch can never be
# refused by this limit, small enough that the pre-allocation check it
# guards still means something on a 32-bit gateway with 512 MB.
MAX_FRAME_SIZE = 128 * 1024

# A payload is JSON and JSON nests. Python's parser recurses, so a deeply
# nested body is a stack exhaustion dressed as a message -- and step 7 is
# the LAST step precisely so a frame has to be authentic before it can try.
# The cap is belt and braces for the authenticated case: a compromised
# gateway should not be able to take the server down with its own key.
MAX_JSON_DEPTH = 32


class FrameError(Exception):
    """Base. Every rejection below is a distinct type, because the server's
    response differs: some are counted per source, some per client_id, and
    one of them (sequence reuse) skips the graduated ladder entirely."""


class FrameTooShort(FrameError):
    """Fewer bytes than a frame needs. Not a rejection -- read more."""
    def __init__(self, needed: int):
        super().__init__(f"need {needed} bytes")
        self.needed = needed


class FrameLengthInvalid(FrameError):
    """Step 1. Below MIN_LENGTH or above MAX_FRAME_SIZE, decided before a
    body buffer is allocated."""


class FrameVersionUnsupported(FrameError):
    """0x01 is the single valid value. Reserved and unbranched."""


class ClientIdInvalid(FrameError):
    """Step 3, encoding half. Printable ASCII, null-padded right, no
    embedded nulls. Rejected before key lookup, so a malformed id cannot
    reach the key store."""


class ClientIdUnknown(FrameError):
    """Step 3, lookup half. §10.6: counted per SOURCE, never per client_id
    -- counting per client_id would let an attacker fill the counter table
    with ids of their choosing."""


class AuthenticationFailed(FrameError):
    """Step 4. A bad tag rejects the frame, does not process it, and alerts
    a human -- never a silent drop (§10.3)."""


class SequenceRejected(FrameError):
    """Step 5. Strictly-greater, per client_id per direction. Reuse is the
    signature of a cloned key and §10.6 sends it straight to the immediate
    path, bypassing the graduated ladder."""
    def __init__(self, got: int, floor: int):
        super().__init__(f"seq {got} is not above the last accepted {floor}")
        self.got, self.floor = got, floor



def enable_keepalive(sock, *, idle: int = 30, interval: int = 10,
                     count: int = 3) -> None:
    """Make the OS notice a peer that stopped answering.

    WITHOUT THIS A PULLED CABLE IS INVISIBLE TO THE END THAT IS NOT
    WRITING. TCP has no idea the link is gone: select() never reports the
    socket readable, because nothing is arriving and nothing ever will,
    and a write disappears into the kernel's buffer to be retransmitted
    for roughly fifteen minutes before it finally errors. Both ends sit
    there believing they are connected.

    Measured on the lab gateway 2026-11-13T02:09: the operator pulled the
    network cable, cashed out successfully from the validation pool --
    which is exactly what the pool is for -- and then plugged the cable
    back in. The server had already given up ("WinError 121, the
    semaphore timeout period has expired") but the gateway client had
    not, so it never reconnected. Five minutes later the link was still
    down, with no error on either side.

    Keepalive turns that into about a minute: idle seconds of quiet, then
    `count` probes `interval` apart, then the socket errors and the
    client's existing reconnect loop does the rest.

    Every option is best-effort. A platform that lacks one is not a
    platform where the link should refuse to run, so each is attempted
    and skipped if absent -- but SO_KEEPALIVE itself is universal, and on
    its own it still gets there, just on the OS default timer.
    """
    # BEST-EFFORT MEANS BEST-EFFORT, INCLUDING THE METHOD NOT EXISTING.
    #
    # 2026-11-13, and it took the lab server down on every connection:
    #
    #   File "gateway\\service.py", line 1335, in handle
    #     frame.enable_keepalive(raw)
    #   File "gateway\\frame.py", line 162, in enable_keepalive
    #     sock.ioctl(socket.SIO_KEEPALIVE_VALS,
    #   AttributeError: 'TransportSocket' object has no attribute 'ioctl'
    #
    # asyncio hands the callback a TransportSocket, a deliberately
    # narrowed proxy that does NOT expose ioctl. The guard below asked
    # hasattr(socket, "SIO_KEEPALIVE_VALS") -- a question about the
    # MODULE, true on every Windows build -- and then called a method on
    # the SOCKET that was not there. AttributeError is not OSError, so
    # nothing caught it, client_connected_cb died, and the gateway sat in
    # "the server closed the connection; retrying in 1s" forever.
    #
    # A keepalive timer is an optimisation on top of a link that already
    # works. It must never be the reason a connection fails to start, so
    # every call here is guarded by both hasattr on the OBJECT and a
    # catch wide enough for a method that is missing or refuses its
    # arguments.
    _SKIPPABLE = (OSError, AttributeError, ValueError, TypeError)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except _SKIPPABLE:
        return
    # Windows has no TCP_KEEPIDLE; it takes the same three numbers
    # through an ioctl, in milliseconds, and derives the count itself.
    if hasattr(socket, "SIO_KEEPALIVE_VALS"):
        if hasattr(sock, "ioctl"):
            try:
                sock.ioctl(socket.SIO_KEEPALIVE_VALS,
                           (1, idle * 1000, interval * 1000))
            except _SKIPPABLE:
                pass
        return
    for name, value in (("TCP_KEEPIDLE", idle),
                        ("TCP_KEEPINTVL", interval),
                        ("TCP_KEEPCNT", count)):
        option = getattr(socket, name, None)
        if option is None:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, option, value)
        except _SKIPPABLE:
            pass


class MessageTypeUnknown(FrameError):
    """Step 6, and it happens AFTER verification on purpose: an attacker
    without a key must not be able to probe which type values exist."""
    def __init__(self, value: int):
        super().__init__(f"unknown message type 0x{value:02X}")
        self.value = value


class PayloadInvalid(FrameError):
    """Step 7. Not JSON, not an object, or nested past MAX_JSON_DEPTH."""


class MessageType:
    """§10.2. Values are wire constants; do not renumber."""
    HEARTBEAT = 0x01          # G->S  alive signal and state (§10.4)
    PULL_INVITE = 0x02        # S->G  invite_id, max_events, optional top-up
    EVENT_BATCH = 0x03        # G->S  up to max_events events, oldest first
    ACK = 0x04                # S->G  per row identity, after a durable commit
    ON_DEMAND_PULL = 0x05     # S->G  request a fresh LP read (§10.7)
    ON_DEMAND_RESULT = 0x06   # G->S  the LP reply, or "unreachable"
    ALERT = 0x07              # G->S  HMAC failure, identity mismatch, ...
    ROTATE_KEY = 0x10         # S->G  key rotation (§10.5)
    REVOKE = 0x11             # S->G  key revocation
    DISABLE = 0x12            # S->G  with reason; §8.1 governs when
    ENABLE = 0x13             # S->G
    POOL_REPLACE = 0x14       # S->G  new epoch, revoke-prior-available (§7.4)
    # AFT_TRANSFER is the first S->G type that MOVES MONEY ONTO A MACHINE.
    # Added 2026-11-12 at the operator's request. The gateway refuses it
    # unless the poller was started with --allow-server-aft, because this
    # reverses the standing read-only posture of 2026-11-08 ("no AFT fund
    # transfer, no machine state change") and that reversal should be a
    # thing somebody typed, per cabinet, not a default.
    AFT_TRANSFER = 0x15       # S->G  push credits to the EGM (§8.3)
    # Key rotation by exchange, 2026-11-30 (gateway/rotation.py). ROTATE_KEY
    # above carries the server's public half and NEVER key material. The
    # 2026-11-10 design gave the acknowledgement 0x15, which AFT_TRANSFER
    # took two days later; values are wire constants, so it moves, not AFT.
    ROTATE_ACK = 0x16         # G->S  the gateway's public half
    ROTATE_CONFIRM = 0x17     # S->G  the first frame under the new key
    # Releases of the gateway's own code, relayed by the server because a
    # gateway has no internet (operator, 2026-11-30). gateway/release.py.
    # The gateway asks for each piece, so it sets the pace and can resume.
    UPDATE_OFFER = 0x18       # S->G  a signed statement about a release
    UPDATE_WANT = 0x19        # G->S  version, offset
    UPDATE_DATA = 0x1A        # S->G  version, offset, one piece
    # Operator, 2026-11-30: "server should be able to restart the services
    # (if the gateway can't do it itself)". Names services, runs nothing.
    RESTART = 0x1B            # S->G  which of the gateway's services
    # The cashdesk has closed the gaming day. A gateway with a session
    # open marks the moment with a `split` row, which starts a new
    # segment; one with none does nothing. Carries the day's number.
    GAMING_DAY = 0x1C         # S->G  the gaming day has been closed
    VALIDATION_QUERY = 0x20   # G->S  ticket-in: number read from escrow (§9)
    VALIDATION_RESPONSE = 0x21  # S->G  ALLOW with amount, or REJECT + reason
    REDEMPTION_RESULT = 0x22  # G->S  completion status read from the machine


KNOWN_TYPES = frozenset(
    v for k, v in vars(MessageType).items() if not k.startswith("_"))

# Which direction each type may travel. A HEARTBEAT arriving AT a gateway is
# not a heartbeat, it is a replayed frame pointed the wrong way, and §10.1
# names message-confusion as a thing the header exists to prevent.
GATEWAY_TO_SERVER = frozenset({
    MessageType.HEARTBEAT, MessageType.EVENT_BATCH,
    MessageType.ON_DEMAND_RESULT, MessageType.ALERT,
    MessageType.VALIDATION_QUERY, MessageType.REDEMPTION_RESULT,
    MessageType.ROTATE_ACK, MessageType.UPDATE_WANT})
SERVER_TO_GATEWAY = frozenset({
    MessageType.PULL_INVITE, MessageType.ACK, MessageType.ON_DEMAND_PULL,
    MessageType.ROTATE_KEY, MessageType.REVOKE, MessageType.DISABLE,
    MessageType.ENABLE, MessageType.POOL_REPLACE,
    MessageType.VALIDATION_RESPONSE, MessageType.AFT_TRANSFER,
    MessageType.ROTATE_CONFIRM, MessageType.UPDATE_OFFER,
    MessageType.UPDATE_DATA, MessageType.RESTART, MessageType.GAMING_DAY})
assert GATEWAY_TO_SERVER | SERVER_TO_GATEWAY == KNOWN_TYPES
assert not (GATEWAY_TO_SERVER & SERVER_TO_GATEWAY)


def encode_client_id(client_id: str) -> bytes:
    """24 bytes, printable ASCII, null-padded on the right."""
    raw = client_id.encode("ascii", errors="strict")
    if not raw:
        raise ClientIdInvalid("client_id is empty")
    if len(raw) > CLIENT_ID_BYTES:
        raise ClientIdInvalid(
            f"client_id is {len(raw)} bytes; the header field is "
            f"{CLIENT_ID_BYTES}")
    if any(b < 0x20 or b > 0x7E for b in raw):
        raise ClientIdInvalid("client_id must be printable ASCII")
    return raw.ljust(CLIENT_ID_BYTES, b"\x00")


def decode_client_id(raw: bytes) -> str:
    """The inverse, and strict about it.

    NULL-PADDED ON THE RIGHT, with no embedded nulls -- so "A\\x00B" padded
    out is not a valid field even though it is 24 bytes. Accepting it would
    make two different ids compare equal after a naive strip, which is a
    key-lookup confusion.
    """
    if len(raw) != CLIENT_ID_BYTES:
        raise ClientIdInvalid(f"client_id field is {len(raw)} bytes")
    stripped = raw.rstrip(b"\x00")
    if not stripped:
        raise ClientIdInvalid("client_id is all nulls")
    if b"\x00" in stripped:
        raise ClientIdInvalid("client_id has an embedded null")
    if any(b < 0x20 or b > 0x7E for b in stripped):
        raise ClientIdInvalid("client_id is not printable ASCII")
    return stripped.decode("ascii")


def _tag(key: bytes, covered: bytes) -> bytes:
    """HMAC-SHA256 truncated to 16 bytes, over EVERY byte of the frame
    except the tag -- the length prefix included.

    §10.1: "A tag over the payload alone would leave client_id and seq
    rewritable outside tag coverage." The length prefix is in there too, so
    a frame cannot be re-described as a shorter or longer one.
    """
    return hmac.new(key, covered, sha256).digest()[:TAG_BYTES]


def encode(*, client_id: str, message_type: int, seq: int, payload: dict,
           key: bytes) -> bytes:
    """Build one authenticated frame."""
    if message_type not in KNOWN_TYPES:
        raise MessageTypeUnknown(message_type)
    if not isinstance(payload, dict):
        raise PayloadInvalid("payload must be a JSON object")
    if not 0 <= seq < 2 ** 64:
        raise ValueError(f"seq {seq} does not fit in {SEQ_BYTES} bytes")
    body = json.dumps(payload, separators=(",", ":"),
                      sort_keys=True).encode("utf-8")
    length = HEADER_BYTES + len(body) + TAG_BYTES
    if length > MAX_FRAME_SIZE:
        raise FrameLengthInvalid(
            f"frame would be {length} bytes, over MAX_FRAME_SIZE "
            f"{MAX_FRAME_SIZE}")
    covered = (struct.pack(">I", length) + bytes([VERSION])
               + encode_client_id(client_id) + bytes([message_type])
               + struct.pack(">Q", seq) + body)
    return covered + _tag(key, covered)


@dataclass(frozen=True)
class Frame:
    client_id: str
    message_type: int
    seq: int
    payload: dict
    size: int          # total bytes consumed off the wire
    # Which of the keys `key_for` offered authenticated this frame: 0 for
    # the first. During a key rotation two keys are valid for a moment, and
    # which one the other end used is how each side learns it may let go
    # of the old one.
    key_index: int = 0


def json_depth(body: bytes) -> int:
    """Maximum nesting depth, counted WITHOUT parsing.

    A scanner rather than json.loads, because the point is to decide
    whether parsing is safe. It tracks string state and escapes so a brace
    inside a string literal does not count -- the same mistake a naive
    guard makes, and this project has made six times elsewhere.
    """
    depth = max_depth = 0
    in_string = escaped = False
    for byte in body:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:        # backslash
                escaped = True
            elif byte == 0x22:        # quote
                in_string = False
            continue
        if byte == 0x22:
            in_string = True
        elif byte in (0x7B, 0x5B):    # { [
            depth += 1
            max_depth = max(max_depth, depth)
        elif byte in (0x7D, 0x5D):    # } ]
            depth -= 1
    return max_depth


def decode(data: bytes, *, key_for: Callable[[str], bytes | None],
           seq_floor: Callable[[str], int] | None = None,
           expect_direction: frozenset[int] | None = None) -> Frame:
    """Verify and parse one frame, in the order §10.1 specifies.

    `key_for` returns the pre-shared key for a client_id, or None if it is
    unknown. It may return SEVERAL keys (a tuple or list), tried in order;
    Frame.key_index says which one matched. Only a key rotation offers
    more than one. `seq_floor` returns the last accepted seq for that client_id;
    omit it to skip step 5 (useful for a codec test, never in production).
    `expect_direction` is the set of message types legal on this side.

    Raises FrameTooShort when `data` holds less than a whole frame. That is
    not a rejection -- a TCP reader should read more and call again.
    """
    # --- 1. length, before allocating anything -----------------------------
    if len(data) < LENGTH_BYTES:
        raise FrameTooShort(LENGTH_BYTES)
    (length,) = struct.unpack(">I", data[:LENGTH_BYTES])
    if length < MIN_LENGTH:
        raise FrameLengthInvalid(f"length {length} is below the minimum "
                                 f"{MIN_LENGTH}")
    if length > MAX_FRAME_SIZE:
        raise FrameLengthInvalid(f"length {length} is over MAX_FRAME_SIZE "
                                 f"{MAX_FRAME_SIZE}")
    total = LENGTH_BYTES + length
    if len(data) < total:
        raise FrameTooShort(total)

    # --- 2. header by fixed offset, no parser ------------------------------
    at = LENGTH_BYTES
    version = data[at]; at += 1
    if version != VERSION:
        raise FrameVersionUnsupported(f"version 0x{version:02X}")
    raw_client = data[at:at + CLIENT_ID_BYTES]; at += CLIENT_ID_BYTES
    message_type = data[at]; at += 1
    (seq,) = struct.unpack(">Q", data[at:at + SEQ_BYTES]); at += SEQ_BYTES
    body = data[at:total - TAG_BYTES]
    tag = data[total - TAG_BYTES:total]

    # --- 3. client_id: encoding, then lookup -------------------------------
    client_id = decode_client_id(raw_client)
    key = key_for(client_id)
    if key is None:
        raise ClientIdUnknown(client_id)
    keys = [key] if isinstance(key, (bytes, bytearray)) else [k for k in key if k]
    if not keys:
        raise ClientIdUnknown(client_id)

    # --- 4. authenticate ---------------------------------------------------
    # Every offered key is tried, and the comparison of each is constant
    # time. An empty key is never offered (filtered above): HMAC accepts
    # one, and anyone can compute a tag with it.
    key_index = -1
    for i, candidate in enumerate(keys):
        if hmac.compare_digest(_tag(candidate, data[:total - TAG_BYTES]), tag) \
                and key_index < 0:
            key_index = i
    if key_index < 0:
        raise AuthenticationFailed(f"bad tag from {client_id}")

    # --- 5. replay ---------------------------------------------------------
    if seq_floor is not None:
        floor = seq_floor(client_id)
        if seq <= floor:
            raise SequenceRejected(seq, floor)

    # --- 6. dispatch -------------------------------------------------------
    if message_type not in KNOWN_TYPES:
        raise MessageTypeUnknown(message_type)
    if expect_direction is not None and message_type not in expect_direction:
        raise MessageTypeUnknown(message_type)

    # --- 7. and only now, the parser ---------------------------------------
    if json_depth(body) > MAX_JSON_DEPTH:
        raise PayloadInvalid(f"payload nests deeper than {MAX_JSON_DEPTH}")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise PayloadInvalid(str(e)) from e
    if not isinstance(payload, dict):
        raise PayloadInvalid("payload is not a JSON object")

    return Frame(client_id=client_id, message_type=message_type, seq=seq,
                 payload=payload, size=total, key_index=key_index)
