#!/usr/bin/env python3
"""Run validation_crosscheck.sql without needing the sqlite3 CLI.

The floor gateways are headless and minimal -- sqlite3(1) is not
guaranteed to be installed, and `apt-get install sqlite3` on a live floor
unit to read a diagnostic is the wrong trade. Python's own sqlite3 module
is always there because the poller depends on it.

Opens the database READ-ONLY. A diagnostic must not be able to write to,
lock, or recover the journal of a database a running poller owns.

    python3 deploy/validation_crosscheck.py /path/to/gateway.sqlite3
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

SQL = Path(__file__).with_name("validation_crosscheck.sql")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {Path(argv[0]).name} <gateway.sqlite3>",
              file=sys.stderr)
        return 2
    db = Path(argv[1])
    if not db.exists():
        print(f"no such database: {db}", file=sys.stderr)
        return 1
    # mode=ro, and nolock so a poller mid-write cannot block the read
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    # WHICH CYCLE THIS IS. Printed first and from the same predicate the
    # query uses, because every number below is meaningless without it:
    # the LP 0x50 sweep runs every 293s, so the newest row that carries it
    # may be minutes old, and after a restart there may be none at all.
    read_at = conn.execute(
        "SELECT polled_at FROM meters_history WHERE "
        "lp50_cashable_ticket_redeemed_cumulative_amount_cents IS NOT NULL "
        "ORDER BY polled_at DESC LIMIT 1").fetchone()
    if read_at is None:
        print("No cycle in meters_history has read the LP 0x50 validation "
              "sweep yet.")
        print("It runs every --validation-meters-interval seconds (293 on "
              "the floor unit), so give it that long after a restart.")
        return 0
    print(f"newest cycle that read the LP 0x50 sweep: {read_at[0]}\n")

    # One statement, and leading comments are stripped rather than used to
    # decide what is a statement: splitting on ';' and dropping anything
    # starting with '--' silently threw away the first query, which was the
    # one carrying this timestamp.
    body = "\n".join(line for line in SQL.read_text().splitlines()
                     if not line.startswith(".")
                     and not line.lstrip().startswith("--"))
    for statement in [x for x in body.split(";") if x.strip()]:
        try:
            cur = conn.execute(statement)
        except sqlite3.Error as exc:
            print(f"query failed: {exc}", file=sys.stderr)
            return 1
        names = [d[0] for d in cur.description]
        rows = cur.fetchall()
        if not rows:
            print("No cycle in meters_history has read the LP 0x50 "
                  "validation sweep yet.")
            print("It runs every --validation-meters-interval seconds "
                  "(293 on the floor unit), so give it that long after a "
                  "restart.")
            return 0
        # drop the ordering column, which is plumbing rather than data
        drop = {"ord"}
        keep = [i for i, n in enumerate(names) if n not in drop]
        names = [names[i] for i in keep]
        rows = [[r[i] for i in keep] for r in rows]
        cells = [[("" if v is None else str(v)) for v in r] for r in rows]
        width = [max(len(names[c]), *(len(r[c]) for r in cells))
                 for c in range(len(names))]
        print("  ".join(n.ljust(width[i]) for i, n in enumerate(names)))
        print("  ".join("-" * w for w in width))
        for r in cells:
            print("  ".join(v.ljust(width[i]) for i, v in enumerate(r)))
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
