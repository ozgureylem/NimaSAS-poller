#!/usr/bin/env python3
"""Run this once when a new gateway is attached to a new EGM.

It scans candidate serial ports, finds which SAS address (if any)
responds to a general poll, confirms the find by querying the machine's
SAS version and serial number (long poll 0x54) and its game ID (long
poll 0x1F), and writes a gateway config file a poller can load with
``saspy.config.connect_from_config()``.

This tool is a convenience, not a requirement — a gateway.ini can always
be hand-written (see saspy/config.py's module docstring for the format).

Usage:
    python3 examples/commission_gateway.py
    python3 examples/commission_gateway.py --output /etc/nimasas/gateway.ini
    python3 examples/commission_gateway.py --ports /dev/ttyUSB0 /dev/ttyS0
    python3 examples/commission_gateway.py --address-range 1-8 --yes

WHICH PORT GOES IN THE .ini, which is the operator's rule of 2026-12-09:

    "First time connection of the poller has to write the ini file with
     the correct port that has answered the polling. Current hardware
     uses either ttyS0 or ttyS1, but for sake of being ready for future
     hardware, all available ports including USB ports."

    "whichever port answers the poll, if it doesn't reply c7, continue
     searching a port that has a response to c7. If no other port
     response c7, fallback to the identified port"

So: every port the box has, serial and USB; a port that answers the
general poll AND Table C-7 wins; with no C-7 anywhere, fall back to the
one port that answered; and the port chosen is the port written, never a
default. Two ports that both answer C-7 stop the run outright, prompt or no
prompt -- *"If two ports both answer c7, stop for a person"*. Two that
answer neither stop an unattended run and still offer a choice to a
technician at a terminal, which is where that case was before and is not
something he has ruled on.
"""

from __future__ import annotations

import argparse
import json
import sys

from pathlib import Path

# Run from a clone without installing: examples are the first thing anyone
# tries at a machine, and "pip install -e ." is an easy step to skip.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from saspy.client import SASClient
from saspy.config import DEFAULT_BAUDRATE, GatewayConfig, save_config
from saspy.exceptions import SASError
from saspy.serial_port import open_serial_port
from saspy.transport import SASTransport


# THE LINE THE SERVER READS, and it is one line on purpose.
#
# HIS REQUIREMENT, 2026-12-09: *"I would like it to be reflected to the
# server so one of the candidate ports will be selected from the server."*
#
# Until now the candidates were printed as prose and the exit code was a
# bare 1, which the server's provisioning step turned into "no serial port
# was found, nothing answered, or MORE THAN ONE machine answered: give
# --ports and ONE address". Three causes in one message, no list, and a
# person had to read the raw SSH output to find out which ports had
# actually answered. That is not a choice being offered; it is a log to
# go digging in.
#
# So: ONE line, prefixed and JSON, on stdout. stdout is the channel that
# already crosses the SSH boundary, so the server needs no file transfer
# and no second command -- it greps one line out of what it already
# captured. A file is available too (--candidates-json) for a caller that
# would rather not parse a stream.
CANDIDATES_MARKER = "NIMASAS-CANDIDATES"

# AND A SEPARATE EXIT CODE, because "a person must choose" and "nobody can
# choose, go to the cabinet" are different outcomes and the server should
# not have to tell them apart by reading prose. 2 means the line above is
# present and names the candidates. 1 keeps its old meaning: nothing to
# choose from.
EXIT_AMBIGUOUS = 2

# THE C-7 PROBE'S METER. Total coin in, the first code in Table C-7 and
# the one meter every cabinet on these floors has. The probe only asks
# whether LP 0x6F ANSWERS -- §7.21b lets a machine reply with size 0 for a
# meter it does not keep, and that is still an answer, so a size-0 reply
# counts as C-7 present. Same question decide_c7_support() asks in the
# poller: does 0x6F reply on this link.
C7_PROBE_CODE = 0x0000


def discover_ports() -> list[str]:
    """Every serial port this box has, not only the ones pyserial volunteers.

    HIS REQUIREMENT, 2026-12-09: *"Current hardware uses either ttyS0 or
    ttyS1, but for sake of being ready for future hardware, all available
    ports including USB ports."*

    `list_ports.comports()` is the right starting point and is not
    sufficient by itself. On Linux it walks /sys/class/tty and keeps the
    entries that name a driver, so an onboard 8250 UART can be absent from
    it on exactly the boards whose UART is the one in use -- and a scan
    that never tries /dev/ttyS0 on hardware that uses /dev/ttyS0 fails
    with "nothing responded", which reads as a wiring fault.

    So the device nodes are unioned in directly. Nothing is invented: a
    path is only added if it EXISTS. Sorted so a run is reproducible and
    two runs on one box scan in the same order.
    """
    found: list[str] = []
    try:
        from serial.tools import list_ports
        found.extend(p.device for p in list_ports.comports())
    except Exception as e:                      # noqa: BLE001
        print(f"  (pyserial could not enumerate ports: {e}; "
              "falling back to the device nodes)")

    # The onboard UARTs and the USB adapters, by node. glob, not a guess:
    # a name is kept only if the node is really there.
    import glob
    for pattern in ("/dev/ttyS*", "/dev/ttyUSB*", "/dev/ttyACM*",
                    "/dev/serial/by-id/*"):
        found.extend(glob.glob(pattern))

    return sorted(set(found))


def parse_address_range(spec: str) -> range:
    if "-" in spec:
        lo, hi = spec.split("-", 1)
        return range(int(lo), int(hi) + 1)
    return range(int(spec), int(spec) + 1)


def scan_port(port: str, baudrate: int, addresses: range,
              poll_timeout: float) -> list[tuple[int, bool]]:
    """The addresses on ``port`` that answered, each with whether C-7 replied.

    Returns [(address, answers_c7), ...].

    HIS RULE, 2026-12-09: *"whichever port answers the poll, if it doesn't
    reply c7, continue searching a port that has a response to c7. If no
    other port response c7, fallback to the identified port."*

    So the general poll is no longer the whole question. C-7 is probed in
    the SAME open session as the poll that found the address -- one extra
    exchange per answering address, and answering addresses are rare -- so
    this costs nothing on a quiet scan and saves reopening a port that
    `open_serial_port()` locks exclusively.
    """
    print(f"  Opening {port} at {baudrate} baud...")
    try:
        serial_port = open_serial_port(port, baudrate=baudrate)
    except Exception as e:  # noqa: BLE001 - report and move on to the next port
        print(f"    could not open: {e}")
        return []

    # CLOSE IT EXPLICITLY, because the NEXT thing this tool does is open
    # the same port again.
    #
    # open_serial_port() sets exclusive=True (POSIX TIOCEXCL), so two live
    # handles on one port is a refusal -- "Could not exclusively lock port
    # ... Resource temporarily unavailable". Until 2026-12-09 this function
    # just let `serial_port` go out of scope and relied on CPython
    # refcounting to close it before describe_machine() reopened it. That
    # works, and it is the wrong thing to depend on: describe_machine()
    # does NOT guard its open, so the failure mode was an uncaught
    # traceback rather than a message.
    #
    # It became load-bearing when the server's bare-gateway provisioning
    # script started running this tool unattended with --yes (LAB-PENDING
    # 50): there, a lingering handle also means the poller cannot open the
    # port on the step after, so it exits before creating its database and
    # the failure surfaces two steps from its cause.
    try:
        transport = SASTransport(serial_port, byte_timeout=poll_timeout)
        live: list[tuple[int, bool]] = []
        for address in addresses:
            client = SASClient(transport, address, timeout=poll_timeout)
            try:
                client.general_poll()
            except SASError:
                continue
            # ONE EXTRA EXCHANGE, on an address that has already answered.
            # A SASError here means no C-7, not a dead address: the general
            # poll above already proved the address is alive, so the two
            # answers are independent and both are reported.
            try:
                client.send_extended_meters([C7_PROBE_CODE])
                c7 = True
            except SASError:
                c7 = False
            print(f"    address {address}: responded"
                  f"{', and answers Table C-7' if c7 else ', NO Table C-7'}")
            live.append((address, c7))
        return live
    finally:
        try:
            serial_port.close()
        except Exception:                       # pragma: no cover
            pass


def describe_machine(port: str, address: int, baudrate: int, timeout: float) -> tuple[str, str, str]:
    """Returns (sas_version, serial_number, game_id) — any of which may be
    empty if that particular poll failed or isn't supported.
    """
    # THE OPEN IS GUARDED, and the port is closed on the way out. Both
    # for the same reason as scan_port()'s finally: this is the second
    # open of a port that open_serial_port() locks exclusively, and an
    # unattended caller gets a traceback rather than a message if it
    # raises. A tool that has already found the cabinet should not fail
    # with a stack trace over the machine's NAME.
    try:
        serial_port = open_serial_port(port, baudrate=baudrate)
    except Exception as e:                      # noqa: BLE001
        print(f"  (couldn't reopen {port} to read the machine's details: "
              f"{e}; writing the config without them)")
        return "", "", ""

    sas_version = serial_number = game_id = ""
    try:
        transport = SASTransport(serial_port, byte_timeout=timeout)
        client = SASClient(transport, address, timeout=timeout)

        try:
            info = client.send_sas_version_and_serial()
            sas_version, serial_number = info.sas_version, info.serial_number
        except SASError as e:
            print(f"  (couldn't read SAS version/serial: {e})")

        try:
            machine_info = client.send_gaming_machine_id()
            game_id = machine_info.game_id
        except SASError as e:
            print(f"  (couldn't read gaming machine ID: {e})")
    finally:
        try:
            serial_port.close()
        except Exception:                       # pragma: no cover
            pass

    return sas_version, serial_number, game_id


def report_candidates(candidates: list[tuple[str, int, bool]], reason: str,
                      baud: int, poll_timeout: float,
                      json_path: str | None = None) -> list[dict]:
    """Name every candidate by its CABINET, for a person and for the server.

    HIS REQUIREMENT, 2026-12-09: the candidates are to reach the server so
    one of them can be selected there.

    WHY THE SERIAL NUMBER IS READ HERE AND NOT LATER. A person asked to
    choose between `/dev/ttyS0` and `/dev/ttyS1` is being asked which
    device node they prefer, which is not a question anybody on a floor
    can answer. Asked to choose between serial `000106719` and serial
    `695276266`, they are being asked WHICH CABINET this gateway is for --
    which is the actual decision, and one they can check against the asset
    on the machine's own label.

    It costs two long polls per candidate and runs only when the scan is
    already ambiguous, which is rare. `describe_machine()` swallows a
    SASError per poll and returns empty strings, so a cabinet that will
    not name itself still appears in the list with its port and address.
    """
    rows: list[dict] = []
    for port, address, c7 in candidates:
        sas_version, serial_number, game_id = describe_machine(
            port, address, baud, poll_timeout)
        rows.append({"port": port, "address": address, "c7": c7,
                     "sas_version": sas_version,
                     "serial_number": serial_number, "game_id": game_id})
        print(f"  {port} @ address {address}"
              f"{'  Table C-7: YES' if c7 else '  Table C-7: no'}"
              f"  serial {serial_number or '(unknown)'}"
              f"  game {game_id or '(unknown)'}"
              f"  SAS {sas_version or '(unknown)'}")

    # ONE LINE, so a caller can grep it out of an SSH capture.
    payload = {"reason": reason, "candidates": rows}
    print(f"{CANDIDATES_MARKER} {json.dumps(payload, sort_keys=True)}")
    if json_path:
        try:
            with open(json_path, "w") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
            print(f"  candidates also written to {json_path}")
        except OSError as e:
            # NOT FATAL. The line above already carried it; a missing
            # directory here must not turn a reportable ambiguity into an
            # unreportable one.
            print(f"  (could not write {json_path}: {e}; the "
                  f"{CANDIDATES_MARKER} line above is the same data)")
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", default="gateway.ini", help="config file to write (default: gateway.ini)")
    parser.add_argument("--ports", nargs="+", help="specific ports to scan (default: auto-discover)")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUDRATE, help="SAS is fixed at 19200; override only for non-standard setups")
    parser.add_argument("--address-range", default="1-32", help="SAS addresses to try per port, e.g. 1-32 or 5")
    parser.add_argument("--poll-timeout", type=float, default=0.3, help="seconds to wait per address before moving on")
    parser.add_argument("--yes", "-y", action="store_true", help="write the config without an interactive confirmation")
    parser.add_argument("--candidates-json", metavar="PATH",
                        help="when the scan is ambiguous, also write the "
                             "candidate list here as JSON. The same data is "
                             f"always printed on one {CANDIDATES_MARKER} "
                             "line, which is what the server reads")
    args = parser.parse_args()

    ports = args.ports or discover_ports()
    if not ports:
        print("No serial ports found. Pass --ports explicitly if your ports aren't auto-detected.")
        return 1

    addresses = parse_address_range(args.address_range)
    print(f"Scanning {len(ports)} port(s) x {len(addresses)} address(es)...\n")

    found: list[tuple[str, int, bool]] = []
    for port in ports:
        print(f"{port}:")
        for address, c7 in scan_port(port, args.baud, addresses, args.poll_timeout):
            found.append((port, address, c7))

    if not found:
        print("\nNothing responded. Check wiring, baud rate, and that an address is actually "
              "configured on the machine — a wrong address is the most common cause of silence.")
        return 1

    # WHICH CANDIDATE WINS, and the rule is his, 2026-12-09:
    #
    #   "whichever port answers the poll, if it doesn't reply c7, continue
    #    searching a port that has a response to c7. If no other port
    #    response c7, fallback to the identified port"
    #
    # So C-7 is the discriminator, and it is the right one: the whole
    # project reads money from Table C-7 (CLAUDE.md rules 1 and 2), so a
    # port that answers the general poll but not C-7 is a port this
    # gateway could not do its job on. Before today the scan did not ask,
    # and with --yes it REFUSED whenever more than one pair answered --
    # which on future hardware with a second live UART would have stopped
    # provisioning on a box that had an obvious right answer.
    #
    # WHAT IS STILL A REFUSAL, deliberately. Two ports that BOTH answer
    # C-7 is not ambiguity this tool may resolve: it means two cabinets,
    # or one cabinet wired twice, and either is a floor fact a person has
    # to settle. Same for two that answer the poll and neither answers
    # C-7 -- "fallback to the identified port" names ONE port, and there
    # is no identified port when there are two. His standing preference
    # decides both: "i prefer false refusal than falsely accepting".
    with_c7 = [c for c in found if c[2]]
    without = [c for c in found if not c[2]]

    def _list(candidates):
        for i, (p, a, c) in enumerate(candidates):
            print(f"  [{i}] {p} @ address {a}"
                  f"{'  (answers Table C-7)' if c else '  (no Table C-7)'}")

    if len(with_c7) == 1:
        port, address, _ = with_c7[0]
        if without:
            print(f"\n{len(found)} live (port, address) pairs, and exactly one "
                  f"answers Table C-7. Choosing {port} @ address {address} by "
                  "the operator's rule: the port that replies to C-7 wins.")
            _list(found)
    elif len(with_c7) > 1:
        # NO PROMPT HERE, AND THAT IS HIS RULING, 2026-12-09: "If two ports
        # both answer c7, stop for a person."
        #
        # Not even interactively. The first version of this offered a
        # chooser to a technician at a terminal, which is a convenience
        # worth less than the rule is worth: two ports answering C-7 means
        # two cabinets, or one cabinet wired twice, and picking one from a
        # list is guessing with extra steps. Somebody should look at the
        # wiring. One behaviour rather than two also keeps his "we can't
        # use two different parameters (1 for lab and another 1 for the
        # floor)".
        print(f"\n{len(with_c7)} ports answer Table C-7 — that is two cabinets, "
              "or one cabinet wired twice, and neither is this tool's call:")
        report_candidates(with_c7, "multiple_c7", args.baud,
                          args.poll_timeout, args.candidates_json)
        print("\nSTOPPING. Nothing is written and nothing is chosen "
              "(operator, 2026-12-09: \"If two ports both answer c7, stop "
              "for a person\"). The server can present the candidates above "
              "and re-run this with --ports and ONE --address-range; a "
              "person choosing should check the serial against the label on "
              "the cabinet this gateway is meant to serve, because TWO "
              "cabinets answering one gateway may be a wiring mistake that "
              "choosing would commit rather than fix.")
        return EXIT_AMBIGUOUS
    elif len(found) == 1:
        port, address, _ = found[0]
        print(f"\nNo port answered Table C-7. Falling back to the one port "
              f"that answered the poll, {port} @ address {address}, which is "
              "the operator's rule — but a cabinet with no C-7 is unexpected "
              "on these floors, so check it before trusting its meters.")
    else:
        print(f"\n{len(found)} live (port, address) pairs and NOT ONE answers "
              "Table C-7. There is no single port to fall back to, so this is "
              "a human's call:")
        rows = report_candidates(found, "multiple_without_c7", args.baud,
                                 args.poll_timeout, args.candidates_json)
        if args.yes:
            print("\nRefusing to guess. The server can present the "
                  "candidates above and re-run this with --ports and ONE "
                  "--address-range. A cabinet that answers the poll but not "
                  "C-7 is unexpected on these floors, so this may be a "
                  "cabinet fault rather than a choice.")
            return EXIT_AMBIGUOUS
        for i, row in enumerate(rows):
            print(f"  [{i}] {row['port']} @ {row['address']}  serial "
                  f"{row['serial_number'] or '(unknown)'}")
        choice = input("Choose one by number: ").strip()
        try:
            port, address, _ = found[int(choice)]
        except (ValueError, IndexError):
            print("Not a valid choice.")
            return 1

    print(f"\nUsing {port} @ address {address}. Querying machine details...")
    sas_version, serial_number, game_id = describe_machine(port, address, args.baud, args.poll_timeout)

    config = GatewayConfig(
        port=port,
        address=address,
        baudrate=args.baud,
        timeout=1.0,
        sas_version=sas_version,
        serial_number=serial_number,
        game_id=game_id,
    )

    print(f"\n  port:           {config.port}")
    print(f"  address:        {config.address}")
    print(f"  baudrate:       {config.baudrate}")
    print(f"  SAS version:    {config.sas_version or '(unknown)'}")
    print(f"  serial number:  {config.serial_number or '(unknown)'}")
    print(f"  game ID:        {config.game_id or '(unknown)'}")

    if not args.yes:
        confirm = input(f"\nWrite this to {args.output}? [y/N] ").strip().lower()
        if confirm != "y":
            print("Not written.")
            return 1

    save_config(config, args.output)
    print(f"Written to {args.output}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
