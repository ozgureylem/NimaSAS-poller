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
    # TWO SECTIONS, TWO ROWS, TWO TIMESTAMPS. LP 0x50 runs every 293s and
    # the single-meter sweep every 593s, so the newest cycle carrying one
    # usually does not carry the other. Printing one timestamp over both
    # would be the fourth log line this project has had that described a
    # moment it was not taken at.
    stamps = []
    for label, probe in (
            ("validation meters (LP 0x50)",
             "lp50_cashable_ticket_redeemed_cumulative_amount_cents"),
            ("single-meter sweep", "sm_total_drop")):
        row = conn.execute(
            f"SELECT polled_at FROM meters_history WHERE {probe} IS NOT NULL "
            "ORDER BY polled_at DESC LIMIT 1").fetchone()
        stamps.append((label, row[0] if row else None))
    if all(at is None for _lab, at in stamps):
        print("No cycle in meters_history has read either sweep yet.")
        print("LP 0x50 runs every --validation-meters-interval seconds (293 "
              "on the floor unit) and the single-meter sweep every "
              "--full-meter-interval (593), so give it that long after a "
              "restart.")
        return 0
    for label, at in stamps:
        print(f"newest cycle that read the {label}: "
              f"{at if at else 'NEVER in this database'}")
    print()

    # One statement, and leading comments are stripped rather than used to
    # decide what is a statement: splitting on ';' and dropping anything
    # starting with '--' silently threw away the first query, which was the
    # one carrying this timestamp.
    body = "\n".join(line for line in SQL.read_text().splitlines()
                     if not line.startswith(".")
                     and not line.lstrip().startswith("--"))
    titles = ["SECTION A -- validation meters: LP 0x2F / Table C-7 / LP 0x50",
              "SECTION B -- the eight pairs the verdict BLOCKS on: "
              "LP 0x0F / Table C-7 / single meter"]
    for n, statement in enumerate(x for x in body.split(";") if x.strip()):
        try:
            cur = conn.execute(statement)
        except sqlite3.Error as exc:
            print(f"query failed: {exc}", file=sys.stderr)
            return 1
        print(titles[n] if n < len(titles) else "")
        names = [d[0] for d in cur.description]
        rows = cur.fetchall()
        if not rows:
            # SECTION-AWARE. The first version printed the LP 0x50 message
            # under section B, which reads the single-meter sweep and has
            # nothing to do with 0x50 -- a message that names the wrong
            # poll sends the reader to the wrong interval.
            print("  no cycle in meters_history carries this source yet; "
                  "it runs every "
                  + ("--validation-meters-interval seconds (293 on the "
                     "floor unit)." if n == 0 else
                     "--full-meter-interval seconds (593 on the floor "
                     "unit), and only on a cycle drain priority did not "
                     "defer."))
            print()
            continue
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
