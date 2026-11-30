#!/usr/bin/env python3
"""Read one survey capture back and say whether the cabinet answered.

A survey writes captures/<timestamp>.json and prints a summary once, to
the terminal. capture_diff.py compares TWO captures; until this existed
there was no way to ask a single one "did this actually work", which
meant scrolling back for a line that had already gone.

The question it answers, in one line at the top: did Table C-7 come
back, and how much of it.

Read-only, and it opens no serial port -- safe to run on a live gateway
while it is polling, or on a copy anywhere else.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sql_poll_logger import TABLE_C7_EXTENDED_CODES  # noqa: E402

IDENTITY_FIELDS = ("asset_number", "serial_number", "sas_version", "game_id",
                   "additional_id", "games_implemented", "denomination_code",
                   "max_bet", "machine_date", "machine_time")


def newest(directory: Path) -> Path | None:
    files = sorted(directory.glob("*.json"))
    return files[-1] if files else None


def summarise(path: Path) -> int:
    data = json.loads(path.read_text())
    raw = data.get("meters_raw") or {}
    answered = {k: v for k, v in raw.items() if v is not None}
    c7_keys = {f"{code:04X}" for code in TABLE_C7_EXTENDED_CODES}
    c7_present = [k for k in c7_keys if raw.get(k) is not None]
    identity = data.get("identity") or {}
    known = {f: identity.get(f) for f in IDENTITY_FIELDS if identity.get(f)}

    print(f"{path.name}")
    note = data.get("note")
    if note:
        print(f"  note: {note}")
    print(f"  taken: {data.get('taken_at_utc')}")
    g = data.get("gateway") or {}
    print(f"  gateway: {g.get('port')} @ {g.get('baud')}, address "
          f"{g.get('sas_address')}, commit {g.get('repo_commit')}")
    print()

    # THE HEADLINE, because it is the only thing most readers want.
    if not answered:
        print("  *** THE CABINET ANSWERED NOTHING. 0 meters. ***")
        print("      Not 'this machine has no meters' -- no long poll "
              "completed at all.")
    elif not c7_present:
        print(f"  *** NO TABLE C-7. {len(answered)} meter(s) answered from "
              "other polls. ***")
    else:
        print(f"  TABLE C-7 ANSWERED: {len(c7_present)} of {len(c7_keys)} "
              "extended code(s)")
    print(f"  meters: {len(answered)} of {len(raw)} code(s) carry a value")
    unsupported = data.get("unsupported_meter_codes") or []
    if unsupported:
        print(f"  {len(unsupported)} code(s) the machine said it does not "
              "implement (a real answer, not silence)")
    print()

    if known:
        print("  identity it gave up:")
        for field, value in known.items():
            print(f"    {field:20} {value}")
    else:
        print("  identity: NOTHING. Not serial, not asset, not SAS version.")
    print()

    games = data.get("games") or []
    print(f"  games: {len(games)}")
    balances = data.get("balances_cents")
    if balances:
        print("  balances (cents): " + ", ".join(
            f"{k}={v}" for k, v in sorted(balances.items())))

    # Non-zero is the number that matters on a RAM-cleared cabinet: a
    # meter reading zero because the spec defines it and a meter reading
    # zero because this business never does that transaction look
    # identical in a report.
    nonzero = sum(1 for v in answered.values() if v)
    print(f"  of the {len(answered)} answered, {nonzero} are NON-ZERO")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("capture", nargs="?",
                    help="a captures/*.json file (default: the newest)")
    ap.add_argument("--dir", default="captures",
                    help="where captures live (default: captures)")
    args = ap.parse_args(argv)

    if args.capture:
        path = Path(args.capture)
        if not path.exists():
            print(f"No such capture: {path}", file=sys.stderr)
            return 2
    else:
        directory = Path(args.dir)
        if not directory.is_dir():
            print(f"No {directory}/ directory here. Run this from the "
                  "gateway's checkout, or pass the file.", file=sys.stderr)
            return 2
        path = newest(directory)
        if path is None:
            print(f"No captures in {directory}/.", file=sys.stderr)
            return 2
    return summarise(path)


if __name__ == "__main__":
    raise SystemExit(main())
