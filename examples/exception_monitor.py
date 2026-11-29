"""Watch a machine's exceptions in plain language while somebody plays it.

Read-only. It general-polls and names what comes back. It never enables
real time event reporting, never changes a setting, never moves money.

Appendix A has 114 exception codes and the interesting ones during play are
0x7E (game has started) and 0x7F (game has ended), plus doors, bills, the
cashout button and handpays. The whole table is in saspy.constants, so this
prints "self test or operator menu has been entered" where the raw byte was
0x84 -- which is the part anyone actually wanted.

    python3 examples/exception_monitor.py /dev/ttyS0 --address 1

ABOUT RTE -- READ THIS BEFORE ENABLING IT
Several codes are marked "(RTE only)": reel stops, cards held, draw card
requests, and coin/credit wagered. Those are only sent when real time event
reporting is on, which the host turns on with long poll 0x0E (Section 12.1).

This library does not implement 0x0E, and that is deliberate for now, because
Section 12.5 says that once RTE is on "gaming machines no longer report
exceptions as single byte codes": every exception comes back as
address, FF, code, data..., CRC. Section 12.3 adds that an event pre-empts a
long poll response, and 12.4 that the host must treat such a reply as a NACK
and re-queue the long poll.

So enabling RTE against this client breaks it everywhere at once -- general
poll reads exactly one byte, and every long poll can come back as an event
instead of its own response. If someone enables it anyway (poll_test_tool
will happily send 0x0E 01), the machine looks dead and the fix is to send
0x0E 00, or power cycle: the spec requires machines to default to
non-RTE polling on power up.

Everything 0x7E/0x7F gives you works today, without any of that.

--credits adds the machine's current credits and total coin out to each
GAME HAS ENDED line. Table 12.5.4 carries only the game win, so both are a
separate read -- one LP 0x6F exchange, since they are Table C-7 codes 0x0C
and 0x01 and can be fetched together. Batching is also the more correct
choice: both values then come from the same instant and reconcile against
each other, where two single-meter polls could have a game land between them.
Under RTE that read can itself be pre-empted by the next event, which
section 12.3 permits and 12.4 requires the host to treat as a NACK; the
client reissues the poll and keeps the event, and any event collected that
way is printed marked "arrived during a long poll" rather than dropped.

OBSERVED DEVIATION: section 12.6 says a machine in RTE mode does not report
exception code 00 (no activity) and implies idle by sending nothing at all.
The EGT Premier tested here sends it anyway, as a well-formed five-byte
event with a valid CRC, roughly every poll. This tool treats an RTE event
with code 00 as idle for that reason. Anything relying on "an event arrived,
therefore something happened" needs the same guard.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from saspy.client import SASClient
from saspy.config import load_config
from saspy.constants import MeterCode
from saspy.constants import (
    GENERAL_POLL_EXCEPTIONS_RTE_ONLY,
    describe_exception,
)
from saspy.exceptions import SASError
from saspy.serial_port import open_serial_port
from saspy.transport import SASTransport

# Worth making visually obvious as they scroll past during play.
HIGHLIGHT = {0x7E, 0x7F, 0x66, 0x4F, 0x51, 0x52, 0x3D, 0x3E, 0x67, 0x68, 0x8C}

# Read together in one LP 0x6F exchange so both come from the same instant.
CREDIT_METERS = [int(MeterCode.CURRENT_CREDITS), int(MeterCode.TOTAL_COIN_OUT_CREDITS)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    # EITHER A PORT OR THE INI, and the ini is why this changed.
    #
    # Operator, 2026-11-29: "this information should be pulled from ini
    # file. whatif technician plugs to ttyS1 instead? that's why we have
    # ini file."
    #
    # nimasas-poller.service's ExecStartPre ran this with a HARDCODED
    # /dev/ttyS0 --address 1, on the line below one that passes the
    # poller its ini. Move the cable to ttyS1, update the ini, and the
    # poller follows while this silently fails -- the leading '-' makes
    # it advisory, so the service still starts and nobody notices. What
    # is lost is the RTE disable, and the comment above that ExecStartPre
    # says what that costs: a phantom "exception 0x01" every poll plus
    # misframed long polls on the next start after a hard kill.
    #
    # `port` stays positional and optional so every existing invocation
    # and every documented example keeps working.
    ap.add_argument("port", nargs="?",
                    help="serial port. Give this OR --config, not both.")
    ap.add_argument("--config", metavar="INI",
                    help="read the port, address, baud and timeout from a "
                    "gateway ini instead, e.g. /home/nima-sas/gateway.ini. "
                    "This is what a service unit should use: the ini is "
                    "where the port lives, so it cannot drift from the "
                    "poller's.")
    ap.add_argument("--address", type=int, default=None)
    ap.add_argument("--baud", type=int, default=None)
    ap.add_argument("--timeout", type=float, default=None)
    ap.add_argument("--interval", type=float, default=0.2,
                    help="seconds between polls (spec floor is 0.2; Section 12.2 allows "
                         "0.04 under RTE, which this tool does not use)")
    ap.add_argument("--show-idle", action="store_true",
                    help="also print 0x00 no-activity polls (noisy; off by default)")
    ap.add_argument("--credits", action="store_true",
                    help="after each GAME HAS ENDED, read current credits and total coin out "
                         "and show them on the line. One extra exchange per game: both are "
                         "Table C-7 codes, so LP 0x6F fetches them together.")
    ap.add_argument("--disable-rte", action="store_true",
                    help="send LP 0x0E 00 and exit. Recovery for a machine left in real "
                         "time event mode -- in that state an ordinary poll loop mis-frames "
                         "every reply, so nothing else works until it is cleared.")
    ap.add_argument("--rte", action="store_true",
                    help="enable real time event reporting (LP 0x0E) for this run and "
                         "turn it back off on exit -- adds reel stops, cards held, and "
                         "the data carried by game start/end. A real state change: read "
                         "the RTE notes in this file's docstring first.")
    args = ap.parse_args()

    if bool(args.port) == bool(args.config):
        print("give exactly one of: a serial port, or --config with a "
              "gateway ini", file=sys.stderr)
        return 2
    if args.config:
        try:
            cfg = load_config(args.config)
        except (SASError, OSError) as e:
            print(f"could not read {args.config}: {e}", file=sys.stderr)
            return 2
        args.port = args.port or cfg.port
        if args.address is None:
            args.address = cfg.address
        if args.baud is None:
            args.baud = cfg.baudrate
        if args.timeout is None:
            args.timeout = cfg.timeout
    if args.address is None:
        args.address = 1
    if args.baud is None:
        args.baud = 19200
    if args.timeout is None:
        args.timeout = 0.3

    try:
        port = open_serial_port(args.port, baudrate=args.baud)
    except Exception as e:  # noqa: BLE001
        print(f"Could not open {args.port}: {e}", file=sys.stderr)
        return 2

    client = SASClient(
        SASTransport(port, byte_timeout=args.timeout), args.address, timeout=args.timeout
    )

    if args.disable_rte:
        # Assume it IS on: that is the only reason to run this, and the
        # RTE-aware read path is the one that copes either way.
        client._rte_active = True
        print("Sending LP 0x0E 00 to leave real time event mode...")
        try:
            client.enable_real_time_events(False)
        except SASError as e:
            print(f"Failed: {type(e).__name__}: {e}", file=sys.stderr)
            print("If this keeps failing, power cycle the machine -- section 12 "
                  "requires machines to default to the ordinary polling mode on "
                  "power up.", file=sys.stderr)
            return 1
        print("RTE disabled. Exceptions are single-byte codes again.")
        for event in client.drain_rte_events():
            print(f"  (collected on the way out: 0x{event.code:02X} {event.description})")
        return 0

    print(f"{args.port} @ {args.baud}, address {args.address}, polling every {args.interval}s")
    print("Play the machine. Ctrl-C to stop.\n")
    print(f"{'time':12} {'code':6} description")
    print("-" * 78)

    rte = False
    if args.rte:
        # Enabling is the easy half; guaranteeing it gets turned off again is
        # the half that matters. Everything below runs inside try/finally so a
        # crash or a Ctrl-C cannot walk away leaving the machine in a mode this
        # client's ordinary poll loop cannot read.
        try:
            client.enable_real_time_events(True)
            rte = True
            print("RTE ENABLED (LP 0x0E). Exceptions now arrive as Table 12.5 event")
            print("messages, and will be disabled again on exit.\n")
        except SASError as e:
            print(f"Could not enable RTE: {type(e).__name__}: {e}", file=sys.stderr)
            print("Continuing in the ordinary polling mode.\n", file=sys.stderr)

    seen = Counter()
    polls = failures = 0
    started = time.monotonic()
    try:
        while True:
            polls += 1
            try:
                if rte:
                    event = client.general_poll_rte()
                    if event is None:
                        # Section 12.6: silence IS no activity in this mode.
                        seen[0x00] += 1
                        time.sleep(args.interval)
                        continue
                    seen[event.code] += 1
                    if event.code == 0x00 and not args.show_idle:
                        # Section 12.6 says a machine in this mode does not
                        # report code 00 at all, and implies idle by sending
                        # nothing. The EGT Premier sends it anyway, as a
                        # well-formed 5-byte event with a valid CRC. Treat it
                        # as the idle it plainly is rather than printing a
                        # "no activity" line twice a second.
                        time.sleep(args.interval)
                        continue
                    mark = " *" if event.code in HIGHLIGHT else "  "
                    extra = ""
                    if event.fields:
                        extra = "  " + "  ".join(f"{k}={v}" for k, v in event.fields.items())
                    if args.credits and event.code == 0x7F:
                        # Table 12.5.4 carries only the win, so these have to be
                        # read separately. Both are Table C-7 codes, so one LP
                        # 0x6F exchange fetches them together -- which is not
                        # just cheaper than two single-meter polls but more
                        # correct: both values come from the same instant, so
                        # they reconcile against each other without a game
                        # landing between the two reads.
                        #
                        # Under RTE this read is exactly what 12.3 may pre-empt;
                        # the client reissues it and keeps the event, which
                        # drain_rte_events() below collects so nothing is lost.
                        try:
                            m = client.send_extended_meters(CREDIT_METERS)
                            cur = m.meters.get(int(MeterCode.CURRENT_CREDITS))
                            out = m.meters.get(int(MeterCode.TOTAL_COIN_OUT_CREDITS))
                            extra += f"  CUR_CRED={cur}  COIN_OUT={out}"
                        except SASError as e:
                            extra += f"  CUR_CRED=({type(e).__name__})"
                    for pre_empted in client.drain_rte_events():
                        seen[pre_empted.code] += 1
                        pre_fields = ("  " + "  ".join(f"{k}={v}" for k, v in pre_empted.fields.items())
                                      if pre_empted.fields else "")
                        print(f"{datetime.now():%H:%M:%S.%f}"[:12]
                              + f" 0x{pre_empted.code:02X}  {pre_empted.description}{pre_fields}"
                              + "   [arrived during a long poll]")
                    print(f"{datetime.now():%H:%M:%S.%f}"[:12]
                          + f" 0x{event.code:02X}{mark} {event.description}{extra}")
                    time.sleep(args.interval)
                    continue
                code = client.general_poll()
            except SASError as e:
                failures += 1
                print(f"{datetime.now():%H:%M:%S.%f}"[:12] + f" {'--':6} poll failed: {type(e).__name__}: {e}")
                time.sleep(args.interval)
                continue

            seen[code] += 1
            if code == 0x00 and not args.show_idle:
                time.sleep(args.interval)
                continue

            mark = " *" if code in HIGHLIGHT else "  "
            note = ""
            if code in GENERAL_POLL_EXCEPTIONS_RTE_ONLY:
                # Should be impossible without 0x0E; if it shows up, that is a
                # finding about the machine, not about this tool.
                note = "   [RTE-only code seen WITHOUT RTE enabled -- report this]"
            print(f"{datetime.now():%H:%M:%S.%f}"[:12]
                  + f" 0x{code:02X}{mark} {describe_exception(code)}{note}")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        if rte:
            try:
                client.enable_real_time_events(False)
                print("\nRTE disabled.")
            except SASError as e:
                # Loud, because the machine is now in a mode the ordinary
                # poll loop mis-frames, and nothing else will say so.
                print(f"\nWARNING: could not disable RTE: {type(e).__name__}: {e}",
                      file=sys.stderr)
                print("The machine is still in real time event mode. Send LP 0x0E 00, or"
                      " power cycle it -- section 12 requires machines to default to the"
                      " ordinary polling mode on power up.", file=sys.stderr)

    elapsed = time.monotonic() - started
    print("\n" + "=" * 78)
    print(f"{polls} polls in {elapsed:.0f}s, {failures} failed "
          f"({failures / polls * 100:.2f}%)" if polls else "no polls")
    events = [(c, n) for c, n in seen.items() if c != 0x00]
    if events:
        print("\nexceptions seen:")
        for code, n in sorted(events, key=lambda kv: -kv[1]):
            print(f"   0x{code:02X}  x{n:<5} {describe_exception(code)}")
        if not any(c in (0x7E, 0x7F) for c, _ in events):
            print("\nNo 0x7E/0x7F (game start/end). If games were played, that is")
            print("the finding to chase -- those are queued exceptions and should")
            print("appear in the default polling mode without RTE.")
    else:
        print("\nNothing but 0x00 the whole time.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
