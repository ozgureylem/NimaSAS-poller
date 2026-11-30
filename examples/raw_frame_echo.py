#!/usr/bin/env python3
"""Print what we sent and what came back, side by side. Read-only.

WHY THIS EXISTS. On 2026-11-30 a whole night went into a link fault while
every diagnostic in this repo reported a BYTE COUNT and none reported the
BYTES. wire_diagnostics.py's own summary says "Partial. Record which ones
and report the exact bytes" on every partial run, and nobody did -- so the
same measurement was argued about for eight hours instead of being taken.

What it showed, and what this tool is for:

    poll            TX bytes   expected   received
    0x54 version       2           3          2
    0x1F machine id    2          24          2
    0x0F meters        2          28          2
    0xA0 features      6          12          6
    0x6F C-7 chunk    31          28       25-27

The received count tracks the TRANSMITTED count across three very
different request sizes, and the bytes arriving where the CRC belongs have
included our own command bytes (0xAF, 0x54). That is the signature of our
own transmission coming back, and it cannot be told from a real response
by a byte COUNT -- only by looking at the bytes.

READS UNTIL AN INTER-BYTE GAP, not to an expected length, which is the
whole point: a tool that reads exactly 28 bytes can never tell you that 31
arrived. Same approach as poll_test_tool.py's raw_exchange(), without the
HTTP bench, because a floor gateway is headless.

SAFE ON A LIVE CABINET. The allowlist below is read-only polls only -- no
0x01/0x02 enable/disable, no 0x0E real time events, no 0x94 handpay reset,
no validation, no AFT. Nothing here moves money or changes machine state.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from saspy.bcd import encode_bcd  # noqa: E402
from saspy.binary import encode_binary_le  # noqa: E402
from saspy.constants import LONG_POLL_TYPES, LongPoll, PollType  # noqa: E402
from saspy.exceptions import SASError  # noqa: E402
from saspy.framing import build_command  # noqa: E402
from saspy.serial_port import open_serial_port  # noqa: E402
from saspy.transport import SASTransport  # noqa: E402

# How long a silence means the response is over. At 19200 baud one byte
# occupies ~573us, so 40ms is seventy byte-times -- long enough that a
# machine pausing mid-frame is not mistaken for a machine that has
# finished, short enough to keep a sweep quick.
GAP_SECONDS = 0.040

# (label, command byte, extra data) -- READ-ONLY polls only. See the
# module docstring: anything that changes machine state is deliberately
# absent, so this is safe to point at a cabinet with a player on it.
POLLS: dict[str, tuple[LongPoll, bytes]] = {
    "0x54": (LongPoll.SEND_SAS_VERSION_AND_SERIAL, b""),
    "0x1F": (LongPoll.SEND_GAMING_MACHINE_ID, b""),
    "0x0F": (LongPoll.SEND_METERS_10_THROUGH_15, b""),
    "0xA0": (LongPoll.SEND_ENABLED_FEATURES, encode_bcd(0, 2)),
    "0x1C": (LongPoll.SEND_METERS_EXTENDED_GROUP, b""),
}


def c7_chunk_frame(address: int, codes: int) -> bytes:
    """A Table C-7 chunk exactly as send_extended_meters() builds it.

    The long frame is the interesting one: at 31 bytes transmitted it is
    the only poll in this repo whose request is longer than most of the
    responses, which is what made the TX/RX correlation visible at all.
    """
    poll = LongPoll.SEND_EXTENDED_METERS
    body = encode_bcd(0, 2)
    for code in range(codes):
        body += encode_binary_le(code, 2)
    command_and_data = bytes([poll]) + bytes([len(body)]) + body
    return build_command(address, command_and_data,
                         crc_required=LONG_POLL_TYPES[poll] != PollType.R)


def read_until_gap(serial, transport, timeout: float) -> bytes:
    import time
    deadline = time.monotonic() + timeout
    buf = bytearray()
    last = None
    while time.monotonic() < deadline:
        chunk = serial.read(64)
        if chunk:
            buf.extend(chunk)
            last = time.monotonic()
        elif buf and last and (time.monotonic() - last) > GAP_SECONDS:
            break
        else:
            time.sleep(0.002)
    return bytes(buf)


def verdict(tx: bytes, rx: bytes) -> str:
    """The one judgement a byte count cannot make.

    THE TRAP THIS AVOIDS. A genuine SAS response BEGINS with the address
    and the command byte -- which is byte-for-byte the first two bytes of
    the frame we just sent. So "RX starts with TX" is the NORMAL case for
    a bare address+command poll and says nothing at all. Only agreement
    PAST those two bytes is evidence of an echo, because that is where a
    real reply carries the machine's data and our frame carries ours.

    This is why the Table C-7 chunk matters: at 31 bytes its request has a
    length byte, 26 bytes of meter codes and a CRC after the command, so
    an echo and a reply diverge immediately and visibly.
    """
    if not rx:
        return "SILENCE"
    # The general poll FIRST: on address 1 our own poll byte is 0x81, which
    # is also the NACK for address 1, so the NACK test below would claim a
    # certainty this byte cannot carry.
    if len(tx) == 1:
        # The general poll. Our own poll byte, the NACK and a real Table
        # A-1 code are all the same value here, and one byte cannot tell
        # them apart. Saying so is the useful answer.
        if rx[0] == tx[0]:
            return (f"UNDECIDABLE from one byte: 0x{rx[0]:02X} is our own "
                    "general poll byte, AND the NACK for this address, AND "
                    "an assigned exception code. Send a LONG poll to learn "
                    "anything -- that is what the rest of this sweep is for")
        return f"exception code 0x{rx[0]:02X}"
    if rx[0] == (tx[0] | 0x80) and len(rx) == 1:
        return (f"NACK: 0x{rx[0]:02X} is our address ORed with 0x80 "
                "(client.py: ACK is the address, NACK is address|0x80)")
    if rx[0] != tx[0]:
        return (f"reply claims address 0x{rx[0]:02X}, we polled "
                f"0x{tx[0]:02X}")

    # THE CRC IS THE WITNESS, AND IT IS AT THE END.
    #
    # The first version of this function compared only a PREFIX and called
    # the decisive measurement of 2026-11-30 merely "SUSPICIOUS": the frame
    # came back with its middle corrupted, so agreement stopped at byte
    # four or five -- while the LAST five bytes, our own CRC among them,
    # were identical. The machine computes its CRC over its own data, so
    # ours coming back is one chance in 65,536.
    if len(tx) >= 4 and len(rx) >= 2 and rx[-2:] == tx[-2:]:
        tail = 0
        while tail < min(len(tx), len(rx)) and tx[-1 - tail] == rx[-1 - tail]:
            tail += 1
        exact = " EXACTLY" if rx == tx else ""
        return (f"*** ECHO{exact}: the last {tail} byte(s) are ours, "
                f"INCLUDING THE CRC WE COMPUTED ({tx[-2:].hex(' ')}). A real "
                "reply computes its CRC over its own data -- this is our "
                "transmission coming back ***")

    matched = 0
    for a, b in zip(tx, rx):
        if a != b:
            break
        matched += 1
    # Two is what every legitimate reply shares with our frame.
    beyond = matched - 2
    if beyond <= 0:
        return ("plausible reply: it shares only the address and command "
                "byte with our frame, which is what a real response does")
    if matched == len(rx) == len(tx):
        return "*** ECHO: RX is our own frame, exactly ***"
    if matched == len(rx):
        return (f"*** ECHO, TRUNCATED: all {len(rx)} received byte(s) are "
                f"ours, {beyond} of them PAST the address and command that "
                "a real reply would share ***")
    return (f"suspicious: the first {matched} byte(s) are ours, {beyond} of "
            f"them past the address and command, then it diverges at byte "
            f"{matched + 1}. If the CRC at the end is NOT ours this may be "
            "a real reply over a noisy link rather than an echo")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("port", help="serial device, e.g. /dev/ttyS0")
    ap.add_argument("--address", type=int, default=1)
    ap.add_argument("--baud", type=int, default=19200)
    ap.add_argument("--timeout", type=float, default=1.0)
    ap.add_argument("--repeat", type=int, default=3,
                    help="attempts per poll (default 3) -- a link that is "
                         "intermittent lies to a single sweep")
    ap.add_argument("--c7-codes", type=int, default=12,
                    help="meter codes in the Table C-7 chunk (1-12). The "
                         "request grows 2 bytes per code, which is the "
                         "knob that varies TX length (default 12 = 31 bytes)")
    args = ap.parse_args(argv)

    try:
        serial = open_serial_port(args.port, baudrate=args.baud)
    except Exception as e:  # noqa: BLE001
        print(f"Could not open {args.port}: {e}", file=sys.stderr)
        print("If a poller holds the port, stop it first.", file=sys.stderr)
        return 2
    transport = SASTransport(serial, byte_timeout=args.timeout)

    frames: list[tuple[str, bytes]] = []
    frames.append((f"general poll (address|0x80)",
                   bytes([args.address | 0x80])))
    for label, (poll, extra) in POLLS.items():
        frames.append((
            f"{label} {poll.name.lower()}",
            build_command(args.address, bytes([poll]) + extra,
                          crc_required=LONG_POLL_TYPES[poll] != PollType.R)))
    frames.append((f"0x6F C-7 chunk, {args.c7_codes} code(s)",
                   c7_chunk_frame(args.address, args.c7_codes)))

    print(f"{args.port} @ {args.baud}, address {args.address}, "
          f"{args.repeat} attempt(s) each -- READ-ONLY, nothing is changed")
    print(f"reading until a {GAP_SECONDS * 1000:.0f}ms gap, NOT to an "
          "expected length\n")

    for label, tx in frames:
        print(f"{label}")
        print(f"   TX {len(tx):>2}  {tx.hex(' ')}")
        for attempt in range(1, args.repeat + 1):
            try:
                with transport._lock:            # same single-flight guarantee
                    serial.reset_input_buffer()
                    transport.write_with_wakeup(tx)
                    rx = read_until_gap(serial, transport, args.timeout)
            except SASError as e:
                print(f"   -- {type(e).__name__}: {e}")
                continue
            print(f"   RX {len(rx):>2}  {rx.hex(' ') if rx else '(nothing)'}")
            print(f"        -> {verdict(tx, rx)}")
        print()

    print("If RX is our own frame, the link is returning our transmission "
          "and no byte COUNT could ever have told us. If RX is a plausible "
          "reply, the bytes are the machine's and the fault is in framing "
          "or in the wire, not in a loopback.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
