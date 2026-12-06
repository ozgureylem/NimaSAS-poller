#!/usr/bin/env python3
"""Send LP 0x02 (Startup) or LP 0x01 (Shutdown) to one cabinet, and
nothing else.

THIS EXISTS AS A RECOVERY PATH. --disable-gaming-until-c7-verdict locks a
cabinet out of play and gives it back on a verdict or at its timeout, and
that is safe while the gateway is alive. It is not safe if the gateway
DIES in between -- no process is left to send LP 0x02 -- and whether the
host disable survives an EGM power cycle is an open question
(LAB-PENDING 18). So before anyone tests that deliberately, there has to
be a one-command way back.

    # give play back -- the safe direction, no confirmation
    python3 examples/play_lockout.py /home/nima-sas/gateway.ini --enable

    # lock play out -- confirms first
    python3 examples/play_lockout.py /home/nima-sas/gateway.ini --disable

IT TAKES THE INI, NOT A PORT. Operator, 2026-11-29: "this information
should be pulled from ini file. whatif technician plugs to ttyS1 instead?
that's why we have ini file." The poller reads the port, address, baud
and timeout from there, so a recovery tool that takes them on the command
line is a tool that can be pointed at the wrong cabinet -- by someone
standing in front of a stuck machine, which is the worst moment for it.
--port and --address are still there to OVERRIDE the file, for the case
where the file itself is what is wrong.

THE POLLER OWNS THE SERIAL PORT. Stop it first:

    sudo systemctl stop nimasas-poller.service

connectivity_check.py --test-shutdown also leaves a cabinet enabled,
because it always sends the Startup afterward -- but it DISABLES first,
which is the wrong thing to do to a machine that is already stuck, and
its name says nothing about recovery. One job each.

§7.4.1: a disabled machine still allows CASH-OUT and change/attendant,
and an active one finishes its current game cycle before disabling. The
ACK means the command was ACCEPTED, not that the machine has finished
disabling itself. Exception 0x86 -- out of service by attendant -- is a
SEPARATE condition from this one, measured by the operator 2026-12-05:
LP 0x02 here clears the HOST disable only, it does NOT clear an
attendant's lockout (reserved), and theirs survives a machine reboot.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from saspy.client import SASClient  # noqa: E402
from saspy.config import load_config  # noqa: E402
from saspy.exceptions import SASError  # noqa: E402
from saspy.serial_port import open_serial_port  # noqa: E402
from saspy.transport import SASTransport  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config", help="the gateway ini, e.g. "
                    "/home/nima-sas/gateway.ini -- the port, address, baud "
                    "and timeout come from it")
    ap.add_argument("--port", help="override the ini's [connection] port")
    ap.add_argument("--address", type=int,
                    help="override the ini's [connection] address")
    ap.add_argument("--baud", type=int, help="override the ini's baudrate")
    ap.add_argument("--timeout", type=float, help="override the ini's timeout")
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("--enable", action="store_true",
                      help="LP 0x02 Startup: give play back. The safe "
                           "direction, so it is not confirmed.")
    what.add_argument("--disable", action="store_true",
                      help="LP 0x01 Shutdown: lock play out. Confirms first.")
    ap.add_argument("--yes", action="store_true",
                    help="skip the confirmation on --disable")
    args = ap.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except (SASError, OSError) as exc:
        print(f"could not read {args.config}: {exc}", file=sys.stderr)
        return 2
    # The ini is the source; the flags are an escape hatch for when the
    # ini is the thing that is wrong.
    port = args.port or cfg.port
    address = args.address if args.address is not None else cfg.address
    baud = args.baud or cfg.baudrate
    timeout = args.timeout if args.timeout is not None else cfg.timeout
    overridden = [n for n, v in (("port", args.port),
                                 ("address", args.address),
                                 ("baud", args.baud),
                                 ("timeout", args.timeout)) if v is not None]
    print(f"{args.config}: port {port}, address {address}, {baud} baud"
          + (f"  [OVERRIDDEN on the command line: {', '.join(overridden)}]"
             if overridden else ""))

    if args.disable and not args.yes:
        print(f"About to LOCK OUT PLAY on address {address} at {port}.")
        print("Cash-out and change/attendant keep working (§7.4.1), and an "
              "active machine finishes its current game first.")
        if input("Type yes to send LP 0x01: ").strip().lower() != "yes":
            print("nothing sent")
            return 1

    try:
        serial_port = open_serial_port(port, baudrate=baud)
    except Exception as exc:
        print(f"could not open {port}: {exc}", file=sys.stderr)
        print("Is the poller still running? It owns the port:\n"
              "    sudo systemctl stop nimasas-poller.service",
              file=sys.stderr)
        return 1

    transport = SASTransport(serial_port, byte_timeout=timeout)
    client = SASClient(transport, address, timeout=timeout)
    action = "startup (LP 0x02, play given back)" if args.enable else \
             "shutdown (LP 0x01, play locked out)"
    try:
        if args.enable:
            client.send_startup()
        else:
            client.send_shutdown()
    except SASError as exc:
        print(f"{action} FAILED: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        # SAY WHAT THE FAILURE MEANS FOR THE MACHINE, not just that it
        # happened: whoever runs this is standing in front of a cabinet
        # that may or may not be playable.
        if args.enable:
            print("The cabinet may STILL be locked out. Check the cable and "
                  "the address, then run this again.", file=sys.stderr)
        return 1
    finally:
        try:
            serial_port.close()
        except Exception:                           # pragma: no cover
            pass

    print(f"{action}: accepted by address {address}.")
    if args.enable:
        print("The ACK means the command was accepted. If the cabinet is "
              "still not playable, something else is holding it out -- most "
              "likely an attendant out-of-service (exception 0x86), which is "
              "a separate condition this long poll does not touch.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
