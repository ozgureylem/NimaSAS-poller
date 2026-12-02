#!/usr/bin/env python3
"""How much play belongs to nobody? Measure it, from data already stored.

WHY THIS EXISTS. Money in is the only thing that starts a session
(operator, 2026-12-02), so leftover credit after a close sits in **no
man's land** and anything played with it belongs to no session at all.
His own reading of the consequence:

  *"The only complication will be when consolidation of a customer's
  money in and money out is compared with coin in, coin out and jackpot
  meter deltas.. but as you also know; the the threshold for session
  close for low credit will be so low that we can ignore the
  difference."*

**That is right for two of the six ways a session closes and not for the
other four**, which is why this exists: so the decision to ignore the
difference is taken against numbers from the floor rather than an
estimate.

    S-01     credit reached zero. Leftover is ZERO. No slack at all.
    S-02     Timer_Out, chosen because credit was at or BELOW
             Threshold_Out -- **49 cents, his figure of 2026-12-02**. So
             an S-02 close leaves at most 49c and his argument holds
             exactly here.
    S-02-high  Timer_Out_High, chosen because credit was ABOVE
             Threshold_Out. **The leftover is by definition larger than
             the threshold** -- the long timer exists precisely because
             real money was left on the machine. The threshold argument
             cannot cover this one; it is the case the threshold
             excluded.
    S-12     the parked-machine backstop. Fires at any credit level.
    A3       the machine identity changed. Any credit level.
    S-09     the gaming-day split. Any credit level.

WHAT IS NOT AT RISK, so that this is not read as alarm. The PER-SESSION
balance is immune: it is
`money in + coin out - coin in - money out - change in credit`, and the
change in credit is MEASURED at both ends, so an opening leftover cancels
out of it. The money is immune too -- a ledger row is machine-level and is
written whether or not a session exists. What is exposed is exactly what
he named: a CUSTOMER-level consolidation, where the leftover at open is
money the customer played without funding and the leftover at close is
money they funded without playing.

AND THE CARVE-OUT RECOVERS PART OF THE REST, which is why the uncovered
bucket is not the same thing as the unclaimed one. Operator, 2026-12-02:
a session opened by money in whose card matches the previous session's
owner **claims that leftover**. So a carded player who comes back is
reunited with their own credit however large it was, and what stays
unclaimed is the leftover of UNKNOWN sessions plus carded players who
never return. This tool measures the leftover; whether it was later
claimed is decided on the server from the previous close row's card and
the next open row's card, both of which are on drained rows. **So read
the uncovered column as an upper bound on the unclaimed, never as the
unclaimed itself.**

AND A THIRD TERM HE DID NOT NAME, which is unbounded by any threshold:
the play that happens BETWEEN sessions. Somebody sits down at leftover
credit and plays it with no money in. That produces coin in, coin out,
possibly a jackpot, and no session -- so a reconciliation that sums every
session and compares the total with the machine's own meter deltas will
be short by it. It is not an accounting hole: **every session boundary
row carries all 154 C-7 meters**, so the unowned interval is exactly the
difference between one session's close row and the next one's open row,
and this prints it.

NOTHING HERE POLLS and the file is opened read-only.

READ IN CREDITS, NOT MONEY. The C-7 meters count accounting credits and
Threshold_Out is a credit level, so credits are the unit the comparison
is in. `--denomination N` converts the totals for reporting only.
"""
import argparse
import sqlite3
import sys

COIN_IN = "c7_total_coin_in_credits"
COIN_OUT = "c7_total_coin_out_credits"
JACKPOT = "c7_total_jackpot_credits"
GAMES = "c7_games_played"
BOUNDARY_METERS = (COIN_IN, COIN_OUT, JACKPOT, GAMES)

# The close rules whose leftover the operator's threshold argument covers.
# S-01 leaves zero; S-02 leaves at most Threshold_Out.
COVERED_BY_THE_THRESHOLD = ("S-01", "S-02")


def read_boundaries(conn: sqlite3.Connection) -> list[dict]:
    """Every open and close row, oldest first, with its meters."""
    cols = ", ".join(BOUNDARY_METERS)
    rows = conn.execute(
        f"SELECT id, session_seq, kind, occurred_at, rule, credit, "
        f"card_number, meters_source, {cols} FROM play_session_events "
        f"WHERE kind IN ('open', 'close') ORDER BY occurred_at, id"
    ).fetchall()
    out = []
    for row in rows:
        entry = dict(zip(("id", "session_seq", "kind", "occurred_at", "rule",
                          "credit", "card_number", "meters_source"), row[:8]))
        entry["meters"] = dict(zip(BOUNDARY_METERS, row[8:]))
        out.append(entry)
    return out


def leftover_by_rule(boundaries: list[dict]) -> dict[str, list[int]]:
    """Credit left on the machine at each close, grouped by the rule.

    A close with no credit reading is left out and counted separately by
    the caller: a missing gauge reading is not a zero leftover, and
    recording it as one would make the case look better than it is.
    """
    out: dict[str, list[int]] = {}
    for entry in boundaries:
        if entry["kind"] != "close" or entry["credit"] is None:
            continue
        out.setdefault(entry["rule"] or "(no rule)", []).append(
            int(entry["credit"]))
    return out


def unowned_intervals(boundaries: list[dict]) -> list[dict]:
    """The play between one session's close and the next one's open.

    Only pairs where BOTH rows carry a reading are measured. A boundary
    whose snapshot was unavailable carries 154 NULLs on purpose, and a
    delta taken across one would be invented.
    """
    out = []
    for before, after in zip(boundaries, boundaries[1:]):
        if before["kind"] != "close" or after["kind"] != "open":
            continue
        deltas, usable = {}, True
        for meter in BOUNDARY_METERS:
            lhs, rhs = before["meters"][meter], after["meters"][meter]
            if lhs is None or rhs is None:
                usable = False
                break
            deltas[meter] = int(rhs) - int(lhs)
        out.append({
            "from": before["occurred_at"], "to": after["occurred_at"],
            "closed_session": before["session_seq"],
            "closed_by": before["rule"],
            "credit_left": before["credit"],
            "credit_at_next_open": after["credit"],
            "deltas": deltas if usable else None,
        })
    return out


def session_totals(boundaries: list[dict]) -> dict[str, int]:
    """Coin in, coin out, jackpot and games INSIDE sessions."""
    totals = {m: 0 for m in BOUNDARY_METERS}
    opens: dict[int, dict] = {}
    for entry in boundaries:
        seq = entry["session_seq"]
        if seq is None:
            continue
        if entry["kind"] == "open":
            opens[seq] = entry
        elif entry["kind"] == "close" and seq in opens:
            start = opens.pop(seq)
            for meter in BOUNDARY_METERS:
                lhs, rhs = start["meters"][meter], entry["meters"][meter]
                if lhs is not None and rhs is not None:
                    totals[meter] += int(rhs) - int(lhs)
    return totals


def _money(credits_: int, denom: int | None) -> str:
    if not denom:
        return ""
    whole, part = divmod(credits_ * denom, 100)
    return f"  ({whole:,}.{part:02d} in the cabinet's own currency)"


def report(boundaries: list[dict], threshold: int | None,
           denom: int | None) -> list[str]:
    lines: list[str] = []
    closes = [b for b in boundaries if b["kind"] == "close"]
    no_reading = [b for b in closes if b["credit"] is None]

    lines.append(f"{len(boundaries)} boundary row(s), {len(closes)} close(s)")
    if no_reading:
        lines.append(f"{len(no_reading)} close(s) carried NO credit reading "
                     f"and are left out -- a missing gauge reading is not a "
                     f"zero leftover.")

    by_rule = leftover_by_rule(boundaries)
    if not by_rule:
        lines.append("")
        lines.append("NO CLOSE WITH A CREDIT READING YET. Nothing to "
                     "measure; sessions have to run on a cabinet first.")
        return lines

    lines.append("")
    lines.append("LEFTOVER CREDIT AT CLOSE, by the rule that closed it")
    lines.append(f"  {'rule':>10s} {'closes':>7s} {'total':>12s} "
                 f"{'mean':>10s} {'worst':>10s}  covered by Threshold_Out?")
    lines.append("  " + "-" * 72)
    covered_total = uncovered_total = 0
    for rule in sorted(by_rule):
        vals = by_rule[rule]
        total, worst = sum(vals), max(vals)
        covered = rule in COVERED_BY_THE_THRESHOLD
        if covered:
            covered_total += total
        else:
            uncovered_total += total
        note = "yes" if covered else "** NO -- above it by definition **" \
            if rule == "S-02-high" else "** NO -- any credit level **"
        lines.append(f"  {rule:>10s} {len(vals):>7d} {total:>12,d} "
                     f"{total / len(vals):>10,.1f} {worst:>10,d}  {note}")

    lines.append("")
    if threshold is not None:
        over = [v for vals in by_rule.values() for v in vals if v > threshold]
        lines.append(f"Against --threshold-out {threshold}: "
                     f"{len(over)} close(s) left MORE than the threshold"
                     + (f", worst {max(over):,} credits" if over else ""))
    lines.append(f"leftover under a rule the threshold covers:  "
                 f"{covered_total:>12,d} credits{_money(covered_total, denom)}")
    lines.append(f"leftover under a rule it does NOT cover:     "
                 f"{uncovered_total:>12,d} credits"
                 f"{_money(uncovered_total, denom)}")
    lines.append("  that uncovered figure is an UPPER BOUND on what stays "
                 "unclaimed: a carded player returning to their own "
                 "machine claims their leftover, however large, and the "
                 "server decides that from the cards on the close and open "
                 "rows.")
    if uncovered_total > covered_total:
        lines.append("  -> the UNCOVERED half is the larger one. The "
                     "threshold argument does not carry this cabinet on its "
                     "own.")

    # The term no threshold bounds.
    intervals = unowned_intervals(boundaries)
    measured = [i for i in intervals if i["deltas"]]
    blind = len(intervals) - len(measured)
    played = [i for i in measured if i["deltas"][GAMES] > 0]
    lines.append("")
    lines.append("PLAY BETWEEN SESSIONS -- owned by nobody, bounded by no "
                 "threshold")
    if blind:
        lines.append(f"  {blind} interval(s) not measurable: a boundary's "
                     f"snapshot was unavailable, and a delta across 154 "
                     f"NULLs would be invented.")
    if not measured:
        lines.append("  no measurable interval between sessions yet.")
    else:
        unowned_in = sum(i["deltas"][COIN_IN] for i in measured)
        unowned_out = sum(i["deltas"][COIN_OUT] for i in measured)
        unowned_jp = sum(i["deltas"][JACKPOT] for i in measured)
        unowned_games = sum(i["deltas"][GAMES] for i in measured)
        inside = session_totals(boundaries)
        lines.append(f"  {len(measured)} interval(s), {len(played)} with a "
                     f"game played in them")
        lines.append(f"  {'':>14s} {'inside sessions':>16s} "
                     f"{'between them':>14s} {'unowned share':>14s}")
        for label, meter, unowned in (("coin in", COIN_IN, unowned_in),
                                      ("coin out", COIN_OUT, unowned_out),
                                      ("jackpot", JACKPOT, unowned_jp),
                                      ("games", GAMES, unowned_games)):
            total = inside[meter] + unowned
            share = f"{100.0 * unowned / total:.2f}%" if total else "--"
            lines.append(f"  {label:>14s} {inside[meter]:>16,d} "
                         f"{unowned:>14,d} {share:>14s}")
        lines.append("")
        lines.append("  This is the term to watch. It is not slack at a "
                     "boundary -- it is whole sessions' worth of play that "
                     "no customer owns, and nothing in the rules caps it.")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="the gateway's sqlite3 file. Read-only.")
    ap.add_argument("--threshold-out", type=int, default=None, metavar="N",
                    help="Threshold_Out in credits, to count the closes "
                         "that left more than it")
    ap.add_argument("--denomination", type=int, default=None, metavar="CENTS",
                    help="cents per accounting credit, for the money "
                         "columns. Reporting only; the comparison is in "
                         "credits because the meters are")
    ap.add_argument("--show-intervals", action="store_true",
                    help="print every between-sessions interval")
    args = ap.parse_args(argv)

    # Read-only on purpose: this runs against a live gateway's database
    # while the poller is writing it.
    try:
        conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    except sqlite3.Error as e:
        print(f"cannot open {args.db}: {e}")
        return 2
    try:
        boundaries = read_boundaries(conn)
    except sqlite3.OperationalError as e:
        print(f"{args.db} has no session rows, or is from before "
              f"--play-sessions existed: {e}")
        return 2
    finally:
        conn.close()

    print(f"UNOWNED PLAY, from {args.db}")
    if not boundaries:
        print("  No session boundary rows at all. --play-sessions has not "
              "run on this gateway, or it has and no money has gone in "
              "yet: money in is the only thing that starts a session.")
        return 1
    for line in report(boundaries, args.threshold_out, args.denomination):
        print(f"  {line}" if line else "")

    if args.show_intervals:
        print()
        print(f"  {'closed':>26s} {'by':>10s} {'left':>8s} "
              f"{'games':>7s} {'coin in':>10s} {'coin out':>10s}")
        for i in unowned_intervals(boundaries):
            d = i["deltas"]
            if d is None:
                print(f"  {i['from']:>26s} {str(i['closed_by']):>10s} "
                      f"{'':>8s}  (not measurable)")
                continue
            print(f"  {i['from']:>26s} {str(i['closed_by']):>10s} "
                  f"{i['credit_left'] if i['credit_left'] is not None else '-':>8} "
                  f"{d[GAMES]:>7,d} {d[COIN_IN]:>10,d} {d[COIN_OUT]:>10,d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
