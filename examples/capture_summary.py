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
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sql_poll_logger import TABLE_C7_EXTENDED_CODES  # noqa: E402

# HOW OLD A CAPTURE MAY BE BEFORE ITS AGE IS SHOUTED RATHER THAN PRINTED.
#
# 2026-11-30: this tool was pointed at a gateway's captures/ directory to
# read a survey taken minutes earlier, and quietly summarised one from
# FOUR WEEKS BEFORE -- because the survey had written its file relative to
# the directory it was launched from, and the newest file here was the old
# baseline. The summary was a perfectly good report of the wrong day, and
# the operator caught it only because the machine's own clock reading
# (11012026) was not today's date.
#
# A tool that cannot tell you its evidence is stale is the same fault as a
# link that cannot tell you it is echoing. Two hours, because a survey
# takes minutes and an argument about one takes longer.
STALE_AFTER_HOURS = 2.0

IDENTITY_FIELDS = ("asset_number", "serial_number", "sas_version", "game_id",
                   "additional_id", "games_implemented", "denomination_code",
                   "max_bet", "machine_date", "machine_time")


def _age_hours(taken: str | None) -> float | None:
    if not taken:
        return None
    try:
        when = dt.datetime.fromisoformat(taken)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return (dt.datetime.now(dt.timezone.utc) - when).total_seconds() / 3600.0


def _age_text(hours: float) -> str:
    if hours < 1:
        return f"{hours * 60:.0f} minute(s)"
    if hours < 48:
        return f"{hours:.1f} hour(s)"
    return f"{hours / 24:.1f} day(s)"


def is_meter_capture(path: Path) -> bool:
    """Is this file a meter snapshot at all?

    survey/ holds MIXED content: meter captures, cabinet-NN-screens-*.json
    label files recorded by hand off a machine's own display, and FINDINGS
    markdown. Picking the alphabetically-last *.json and summarising it got
    a screens file reported as "THE CABINET ANSWERED NOTHING" on
    2026-11-30 -- a confident, alarming, entirely wrong answer about a file
    that was never a capture.
    """
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and "meters_raw" in data


def newest(directory: Path) -> Path | None:
    """The newest METER capture, skipping everything that is not one."""
    for path in sorted(directory.glob("*.json"), reverse=True):
        if is_meter_capture(path):
            return path
    return None


def summarise(path: Path) -> int:
    data = json.loads(path.read_text())
    if "meters_raw" not in data:
        # Refuse by name rather than reporting zero meters. A screen-label
        # file has no meters because it is not a meter file, and saying
        # "answered nothing" about it is a false alarm about a cabinet.
        print(f"{path.name} is NOT a meter snapshot -- it has no "
              "'meters_raw'.")
        keys = ", ".join(sorted(data)[:6]) if isinstance(data, dict) else "?"
        print(f"  what it does have: {keys}")
        print("  survey/ mixes meter captures with cabinet-NN-screens-*.json "
              "label files")
        print("  and FINDINGS notes. Pass a capture, or let --dir pick the "
              "newest one.")
        return 2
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

    taken = data.get("taken_at_utc")
    age_hours = _age_hours(taken)
    if age_hours is None:
        print(f"  taken: {taken}")
    elif age_hours >= STALE_AFTER_HOURS:
        print(f"  *** TAKEN {_age_text(age_hours)} AGO: {taken} ***")
        print("  *** THIS IS NOT A RECENT SURVEY. If you just ran one, it "
              "wrote its file")
        print("  *** SOMEWHERE ELSE. There are two places, and they are not "
              "the same:")
        # The PATH stays: a lab reader needs to know where the survey
        # actually writes, and test_the_stale_hint_names_BOTH_output_
        # directories exists because an earlier version sent them back to
        # the search that had already failed. The script is a lab tool, so
        # the line says so for a reader of the public tree.
        print("  ***   deploy/floor-survey.sh (a lab tool, not mirrored) "
              "-> /home/nima-sas/survey (its --dir)")
        print("  ***   meter_snapshot.py by hand -> captures/ RELATIVE TO "
              "YOUR SHELL'S CWD")
        print("  *** So searching only for '*captures*' misses every floor "
              "survey. Try:")
        print("  ***     sudo find / -xdev -name '*.json' -newermt today "
              "2>/dev/null | grep -Ei 'survey|capture'")
    else:
        print(f"  taken: {taken} ({_age_text(age_hours)} ago)")

    machine_date = (data.get("identity") or {}).get("machine_date")
    if machine_date:
        print(f"  the MACHINE's own clock said: {machine_date} "
              "(MMDDYYYY -- check it against the day you expect)")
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
    if len(games) <= 1:
        # game 0 is the cabinet-wide total and is recorded for every
        # snapshot whatever the machine said, so "1" is the floor, not a
        # reading. Printing a bare 1 beside "answered nothing" read as a
        # cabinet with one game -- and in survey_store.py the same number
        # kept the dead-link guard from ever firing.
        print(f"  games: {len(games)} -- that is game 0 only, which is "
              "recorded even when nothing answered")
    else:
        print(f"  games: {len(games)} (game 0 plus "
              f"{len(games) - 1} reported by the machine)")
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
            others = len(list(directory.glob("*.json")))
            print(f"No meter captures in {directory}/.", file=sys.stderr)
            if others:
                print(f"  ({others} .json file(s) there, none of them a "
                      "meter snapshot -- screen labels and notes live here "
                      "too)", file=sys.stderr)
            print("  The floor survey writes to /home/nima-sas/survey by "
                  "default (deploy/floor-survey.sh, not mirrored), NOT "
                  "to captures/.",
                  file=sys.stderr)
            return 2
    return summarise(path)


if __name__ == "__main__":
    raise SystemExit(main())
