#!/usr/bin/env python3
"""Measure this machine's clock offset against an SNTP server. Sets NOTHING.

WHY THIS EXISTS. On 2026-12-01 the operator proposed making the server the
authority for time and syncing each gateway from it once a day, and
estimated the drift between syncs at "a few milliseconds after 24 hours",
adding: "This is just an assumption, I have never measured it." The
estimate is about a thousand times too optimistic -- an ordinary crystal
at 50 ppm is 4.3 s/day, and a 32.768 kHz tuning fork running 20 C above
its turnover point adds more -- but nothing in this repository could
produce a REAL number, so the argument had no evidence on either side.
Every other measurement on this project went the same way until a tool
printed the actual bytes (see raw_frame_echo.py).

Reading the number:

    ppm = (offset2 - offset1) / (t2_mono - t1_mono) * 1e6

Run it twice with a day between and no clock sync in between. 1 ppm is
86.4 ms/day, so:

    0.09 s/day   1 ppm    an oven-controlled oscillator; not this hardware
    1.7  s/day  20 ppm    a good crystal at room temperature
    4.3  s/day  50 ppm    an ordinary PC oscillator -- expect about this
    8.6  s/day 100 ppm    an uncalibrated crystal, or a hot cabinet

A positive offset means the SERVER IS AHEAD, so this clock is SLOW.

This sets nothing and needs no root: it is a measurement, not a sync. It
is also the honest way to size the sync interval before building it --
and if the offset comes back in hours rather than seconds, the finding is
not drift at all but a dead RTC cell or a wrong reference, which is a
different repair.
"""
import socket
import struct
import sys
import time

# SNTP stamps count from 1900; UNIX time from 1970.
NTP_EPOCH_DELTA = 2208988800
SNTP_PACKET_LEN = 48
# Byte 0 of the request: leap 0, version 3, mode 3 (client).
SNTP_CLIENT_HEADER = b"\x1b"

# An offset bigger than this is not drift. It is a dead RTC cell, a clock
# never set, or a reference that is itself wrong -- all of which want a
# person, not a sync.
NOT_DRIFT_SECONDS = 60.0


def query(host: str, port: int = 123,
          timeout: float = 5.0) -> tuple[float, float]:
    """(offset_seconds, round_trip_seconds) against one SNTP server.

    Offset is positive when the server is AHEAD of this machine. The
    round trip cancels out of the average, which is why both the server's
    receive and transmit stamps are read rather than just one.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        t1 = time.time()
        sock.sendto(SNTP_CLIENT_HEADER + (SNTP_PACKET_LEN - 1) * b"\0",
                    (host, port))
        data, _ = sock.recvfrom(SNTP_PACKET_LEN)
        t4 = time.time()
    finally:
        sock.close()
    if len(data) < SNTP_PACKET_LEN:
        raise ValueError(f"short SNTP reply: {len(data)} bytes, "
                         f"expected {SNTP_PACKET_LEN}")
    # 24:32 is the server's receive stamp, 32:40 its transmit stamp.
    t2_i, t2_f, t3_i, t3_f = struct.unpack("!IIII", data[24:40])
    t2 = t2_i - NTP_EPOCH_DELTA + t2_f / 2 ** 32
    t3 = t3_i - NTP_EPOCH_DELTA + t3_f / 2 ** 32
    return (((t2 - t1) + (t3 - t4)) / 2.0, (t4 - t1) - (t3 - t2))


def drift_ppm(offset1: float, mono1: float,
              offset2: float, mono2: float) -> float | None:
    """Drift in ppm between two readings, or None if they are too close
    together to mean anything.

    The elapsed time is MONOTONIC on purpose. Subtracting two wall clocks
    to measure how wrong the wall clock is would fold the error being
    measured into the measurement, and this repository already carries a
    guard for a gateway whose clock stepped backwards (gateway/machine.py).
    """
    elapsed = mono2 - mono1
    if elapsed < 60.0:
        return None
    return (offset2 - offset1) / elapsed * 1e6


def describe(offset: float, rtt: float) -> list[str]:
    """The lines a human reads. Separate from printing so it is testable."""
    out = []
    if abs(offset) > NOT_DRIFT_SECONDS:
        out.append(f"  THIS IS NOT DRIFT: {offset:+.1f} s is far past what "
                   f"any crystal does.")
        out.append(f"  A dead RTC cell, a clock never set, or a reference "
                   f"that is itself wrong.")
    if rtt > 1.0:
        out.append(f"  Round trip {rtt:.1f} s -- the offset is only good to "
                   f"about +/-{rtt / 2:.1f} s.")
    return out


def main(argv: list[str]) -> int:
    host = argv[1] if len(argv) > 1 else "pool.ntp.org"
    port = int(argv[2]) if len(argv) > 2 else 123
    try:
        offset, rtt = query(host, port)
    except Exception as e:
        print(f"CLOCK OFFSET: could not reach {host}:{port} -- "
              f"{type(e).__name__}: {e}")
        print("  No reading taken. This tool sets nothing, so nothing "
              "changed.")
        return 1
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    mono = time.monotonic()
    sense = "SLOW (behind the server)" if offset > 0 else "FAST (ahead)"
    print(f"CLOCK OFFSET vs {host}:{port}")
    print(f"  this machine says : {stamp}Z")
    print(f"  offset            : {offset:+.3f} s -- this clock is {sense}")
    print(f"  round trip        : {rtt * 1000:.1f} ms")
    for line in describe(offset, rtt):
        print(line)
    print()
    print(f"  KEEP THIS LINE: {stamp}Z offset={offset:+.6f} "
          f"mono={mono:.3f} rtt={rtt:.6f}")
    print(f"  Run again in 24 h with no sync between, then:")
    print(f"    ppm = (offset2 - offset1) / (mono2 - mono1) * 1e6")
    print(f"  1 ppm is 86.4 ms/day. Over ~24 h, 1 s of change is ~11.6 ppm.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
