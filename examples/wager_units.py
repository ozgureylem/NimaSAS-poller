#!/usr/bin/env python3
"""What unit is 12.5.3's wager in? Measure it, from data already stored.

THE TWIN OF `game_win_units.py`, AND IT NEEDS A DIFFERENT CABINET. That
module tests the win by varying the GAME denomination. This one tests the
wager, and varying the game denomination does not settle it -- what
settles it is a cabinet whose ACCOUNTING denomination is above one cent.
The two experiments are not the same lab session. That is the first thing
this file exists to say.

WHY. `play_sessions.py` accumulates `wager_cents` into
`rte_total_wager_cents` AS REPORTED, with no conversion. That is right
only if the field is in cents. If it is really in credits, the column is
misnamed and too small by the accounting denomination, and the server's
segment rows inherit the error.

THE ARITHMETIC, and why it is one ratio and not two. The total coin in
meter is in ACCOUNTING credits. Over any window, the money wagered is the
same quantity read two ways:

    coin-in delta (accounting credits) x accounting denomination (cents)
        =  summed wager, IF the wager is in cents

so the measurement is

    ratio = summed wager_cents / coin-in delta

    ratio ~= the accounting denomination   the wager is in CENTS --
                                           play_sessions.py is right
    ratio ~= 1, denomination above 1c      the wager is in ACCOUNTING
                                           CREDITS -- the column is wrong
    accounting denomination IS 1c          the two answers are the same
                                           number. Not decisive, and the
                                           verdict says so

Note what this does NOT need: it holds on a multi-denomination cabinet
without knowing which game was played, because both sides of the identity
are money. The game denomination cancels.

THE SECOND COLUMN IS NOT A SECOND MEASUREMENT, and saying so is the
point. `credits_wagered / coin-in delta` is the main ratio divided by the
game denomination, so it cannot disagree with it; it is printed because
the operator wants the number in front of him, not because it checks
anything.

WHAT IS INDEPENDENT is the game denomination the two wager fields imply,
against the accounting denomination LP 0x1F reports. Those come from
different places -- one from the event, one from the machine's
configuration -- so they can disagree, and when they do it means the
cabinet is running games at a denomination above the one its meters count
in. That is normal on a multi-denomination cabinet and it is the
correlation the operator has said is not yet understood on this side. It
is reported as a measurement, never patched around.

WITHOUT THE ACCOUNTING DENOMINATION THERE IS NO VERDICT. It comes from
LP 0x1F, stored in `interrogations.accounting_denomination`. If no
interrogation has carried it, this prints what it measured and refuses to
conclude, the same rule `reconcile_ready` follows in `play_sessions.py`:
no denomination, no comparison.

WHAT CAN MUDDY IT, reported rather than silently absorbed:

  * a game start the cabinet never queued -- SAS caps the real-time
    event stream (SS2.3.3), and a lost start takes its wager with it while
    coin in still moved. That reads LOW, and low-by-a-little is this
    rather than a unit. The question here is a factor of 100;
  * a window spanning more than one game denomination is still usable for
    the main ratio (money cancels) but says nothing about the second one,
    so it is counted separately;
  * an event whose two wager fields do not divide exactly. Those are
    counted and named, never averaged in.

Nothing here polls, and the file is opened read-only.
"""
import argparse
import json
import sqlite3
import sys

GAME_START = 0x7E

# The meter the wagers must reconcile against. In accounting credits.
COIN_IN = "c7_total_coin_in_credits"

# A window with less movement than this says nothing: rounding and one
# spin's timing dominate the ratio.
MIN_WINDOW_COIN_IN = 20
# How far a ratio may sit from its target and still read as that target.
# Generous on purpose, for the same reason as the win side: a start
# straddling a window boundary moves the ratio, and the question is a
# factor of 100, not a factor of 1.1.
TOLERANCE = 0.25


def read_starts(conn: sqlite3.Connection) -> list[dict]:
    """Game starts with a decoded payload, oldest first."""
    rows = conn.execute(
        "SELECT occurred_at, rte_fields FROM machine_events "
        "WHERE exception_code = ? AND rte_fields IS NOT NULL "
        "ORDER BY occurred_at, id", (GAME_START,)).fetchall()
    out = []
    for at, raw in rows:
        try:
            fields = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(fields, dict):
            out.append({"at": at, "fields": fields})
    return out


def read_meters(conn: sqlite3.Connection) -> list[dict]:
    """Meter rows carrying a coin-in reading, oldest first."""
    rows = conn.execute(
        f"SELECT polled_at, {COIN_IN} FROM meters_history "
        f"WHERE {COIN_IN} IS NOT NULL ORDER BY polled_at, id").fetchall()
    return [{"at": at, "coin_in": int(value)} for at, value in rows]


def accounting_denomination(conn: sqlite3.Connection) -> int | None:
    """Cents per accounting credit, from the last interrogation that
    carried it (LP 0x1F), or None.

    None is a real answer here and not a default: it means the target of
    the comparison is unknown, so there is nothing to compare against.
    """
    try:
        row = conn.execute(
            "SELECT accounting_denomination FROM interrogations "
            "WHERE accounting_denomination IS NOT NULL "
            "ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    value = int(row[0])
    return value if value > 0 else None


def game_denomination(fields: dict) -> int | None:
    """The cents per credit a start implies, or None.

    Same rule as `play_sessions.py` and the win-side twin: the event's own
    two fields divide, or no denomination is taken from them. A
    denomination inferred from a disagreement is worse than none.
    """
    wager, credits = fields.get("wager_cents"), fields.get("credits_wagered")
    if not isinstance(wager, int) or not isinstance(credits, int):
        return None
    if credits <= 0 or wager % credits:
        return None
    return wager // credits


def disagreements(starts: list[dict]) -> int:
    """Starts whose two wager fields do not divide exactly."""
    total = 0
    for start in starts:
        wager = start["fields"].get("wager_cents")
        credits = start["fields"].get("credits_wagered")
        if (isinstance(wager, int) and isinstance(credits, int)
                and credits > 0 and wager % credits):
            total += 1
    return total


def windows(starts: list[dict], meters: list[dict]) -> list[dict]:
    """One entry per consecutive pair of meter rows."""
    out = []
    for before, after in zip(meters, meters[1:]):
        inside = [s for s in starts if before["at"] < s["at"] <= after["at"]]
        cents = [s["fields"]["wager_cents"] for s in inside
                 if isinstance(s["fields"].get("wager_cents"), int)]
        credits = [s["fields"]["credits_wagered"] for s in inside
                   if isinstance(s["fields"].get("credits_wagered"), int)]
        denoms = {d for d in (game_denomination(s["fields"]) for s in inside)
                  if d is not None}
        out.append({
            "from": before["at"], "to": after["at"],
            "coin_in_delta": after["coin_in"] - before["coin_in"],
            "summed_cents": sum(cents), "summed_credits": sum(credits),
            "games": len(cents), "denoms": sorted(denoms),
        })
    return out


def usable(window: dict) -> bool:
    """A window that can carry evidence for the main ratio.

    It does NOT require a single game denomination: the main identity is
    money on both sides, so a mixed window still measures the unit. Only
    the second ratio needs one denomination.
    """
    return (window["games"] > 0
            and window["summed_cents"] > 0
            and window["coin_in_delta"] >= MIN_WINDOW_COIN_IN)


def _reads_as(mean: float, acct: int) -> str:
    if abs(mean - acct) <= max(TOLERANCE * acct, TOLERANCE):
        if acct == 1:
            return "CENTS or CREDITS -- at 1c they are the same number"
        return f"CENTS (ratio ~= the {acct}c accounting denomination)"
    if abs(mean - 1.0) <= TOLERANCE:
        return "ACCOUNTING CREDITS (ratio ~= 1)"
    if mean < 1.0 - TOLERANCE:
        return "BELOW BOTH -- starts missing from the stream, or neither"
    return "NEITHER -- look at the windows below"


def verdict(all_windows: list[dict], acct: int | None,
            bad_fields: int) -> tuple[str, list[str]]:
    """The answer, or an honest statement of why there is not one yet."""
    lines: list[str] = []
    good = [w for w in all_windows if usable(w)]
    thin = [w for w in all_windows if w["games"] and not usable(w)]

    if bad_fields:
        lines.append(
            f"{bad_fields} start(s) IGNORED: wager_cents does not divide by "
            f"credits_wagered, so the two fields disagree about the game "
            f"denomination. Their money is still in the main ratio; only "
            f"their denomination is not.")
    if thin:
        lines.append(
            f"{len(thin)} window(s) EXCLUDED: too little movement to carry a "
            f"ratio (needs {MIN_WINDOW_COIN_IN}+ coin in and a wager).")

    if not good:
        lines.append(
            "NO USABLE WINDOW. Play the cabinet with the poller running and "
            "run this again. What makes it DECISIVE is a cabinet whose "
            "ACCOUNTING denomination is above one cent -- not a different "
            "game denomination, which cancels out of this measurement.")
        return "NO DATA", lines

    by_denom: dict[int, list[tuple[float, float]]] = {}
    mixed: list[tuple[float, float]] = []
    for w in good:
        ratios = (w["summed_cents"] / w["coin_in_delta"],
                  (w["summed_credits"] / w["coin_in_delta"]
                   if w["coin_in_delta"] else 0.0))
        if len(w["denoms"]) == 1:
            by_denom.setdefault(w["denoms"][0], []).append(ratios)
        else:
            mixed.append(ratios)

    overall = [w["summed_cents"] / w["coin_in_delta"] for w in good]
    mean_overall = sum(overall) / len(overall)

    lines.append("")
    if acct is None:
        lines.append("accounting denomination: NOT KNOWN -- no interrogation "
                     "has carried LP 0x1F's value")
    else:
        lines.append(f"accounting denomination: {acct}c per credit "
                     f"(LP 0x1F, last interrogation that carried it)")
    lines.append(f"windows measured: {len(good)}      "
                 f"mean wager / coin-in: {mean_overall:.3f}")
    lines.append("")
    lines.append(f"{'game denom':>12s} {'windows':>8s} {'wager/coin-in':>14s}"
                 f" {'credits/coin-in':>16s}")
    lines.append("  " + "-" * 56)
    for denom in sorted(by_denom):
        pairs = by_denom[denom]
        cents_mean = sum(p[0] for p in pairs) / len(pairs)
        credits_mean = sum(p[1] for p in pairs) / len(pairs)
        lines.append(f"{denom:>10d}c {len(pairs):>8d} {cents_mean:>14.3f}"
                     f" {credits_mean:>16.3f}")
    if mixed:
        cents_mean = sum(p[0] for p in mixed) / len(mixed)
        lines.append(f"{'mixed':>11s} {len(mixed):>8d} {cents_mean:>14.3f}"
                     f" {'n/a':>16s}")

    lines.append("")
    lines.append("  credits/coin-in is the first ratio divided by the game "
                 "denomination. It cannot disagree with it, and is printed "
                 "to be read, not as a check.")

    # The one independent comparison in this module: the denomination the
    # event's two fields imply, against the denomination the machine's
    # own configuration reports. Different sources, so they can disagree.
    if acct is not None:
        above = [d for d in sorted(by_denom) if d != acct]
        if above:
            lines.append("")
            lines.append(
                f"  INDEPENDENT READING: the starts imply game "
                f"denomination(s) {', '.join(f'{d}c' for d in above)} while "
                f"LP 0x1F reports {acct}c per accounting credit. The cabinet "
                f"is running games at a denomination its meters do not count "
                f"in. Normal on a multi-denomination cabinet, and it is the "
                f"correlation the operator says is not yet understood on "
                f"this side -- record it, do not patch around it.")

    if acct is None:
        return "NO ACCOUNTING DENOMINATION -- nothing to compare against", \
            lines + [
                "",
                "The measurement above stands, but its target is unknown. "
                "Run the poller's interrogation against this cabinet (LP "
                "0x1F) and run this again; the ratio then has something to "
                "be equal to."]

    how = _reads_as(mean_overall, acct)
    lines.append("")
    lines.append(f"reads as: {how}")

    if how.startswith("CENTS or CREDITS"):
        return "NOT DECIDABLE ON THIS CABINET -- 1c accounting", lines + [
            "At a 1c accounting denomination cents and credits are the same "
            "number, so no amount of play here can separate them. This "
            "needs a cabinet set above 1c; nothing about the game "
            "denomination substitutes for it."]
    if how.startswith("CENTS"):
        return "CENTS -- DECISIVE", lines + [
            f"The wager summed to the coin-in delta times {acct}c, so it is "
            f"money and not credits. play_sessions.py accumulating it as "
            f"reported into rte_total_wager_cents is correct."]
    if how.startswith("ACCOUNTING CREDITS"):
        return "ACCOUNTING CREDITS -- play_sessions.py IS WRONG", lines + [
            f"The wager summed to the coin-in delta itself, so it is in "
            f"accounting credits and the {acct}c factor is missing. "
            f"rte_total_wager_cents is too small by {acct}x and is "
            f"misnamed; the server's segment rows carry the same error. "
            f"One place fixes it: the accumulation in play_sessions.py."]
    if how.startswith("BELOW BOTH"):
        return "BELOW BOTH -- do not conclude anything", lines + [
            "The wager summed to less than the coin-in delta, which neither "
            "unit explains. The honest first suspect is starts that never "
            "reached the stream; the second is coin in moving for play that "
            "raised no start at all. Read the windows before changing code."]
    return "NEITHER -- do not conclude anything", lines + [
        "The ratio sits at neither 1 nor the accounting denomination. No "
        "single convention explains that, so read the windows first."]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="the gateway's sqlite3 file. Read-only.")
    ap.add_argument("--show-windows", action="store_true",
                    help="print every window, not just the verdict")
    args = ap.parse_args(argv)

    # Read-only on purpose: this runs against a live gateway's database
    # while the poller is writing it, and a measurement must not be able
    # to change what it measures.
    try:
        conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    except sqlite3.Error as e:
        print(f"cannot open {args.db}: {e}")
        return 2
    try:
        starts = read_starts(conn)
        meters = read_meters(conn)
        acct = accounting_denomination(conn)
    except sqlite3.OperationalError as e:
        print(f"{args.db} is not a gateway database, or is from before the "
              f"RTE fields existed: {e}")
        return 2
    finally:
        conn.close()

    print(f"WAGER UNITS, from {args.db}")
    print(f"  {len(starts)} game start(s) with a payload, "
          f"{len(meters)} meter row(s) carrying coin in")
    if not starts:
        print("  No game start carried a payload. That needs --rte: without "
              "it an exception is a bare code with no 12.5.x data at all, "
              "which is the whole reason RTE exists.")
        return 1

    found = windows(starts, meters)
    answer, lines = verdict(found, acct, disagreements(starts))
    for line in lines:
        print(f"  {line}" if line else "")
    print()
    print(f"  VERDICT: {answer}")

    if args.show_windows:
        print()
        print(f"  {'from':>26s} {'games':>6s} {'wager':>9s} "
              f"{'credits':>8s} {'coin in':>8s} {'ratio':>7s}  denoms")
        for w in found:
            ratio = (w["summed_cents"] / w["coin_in_delta"]
                     if w["coin_in_delta"] else float("nan"))
            flag = "" if usable(w) else "  (excluded)"
            print(f"  {w['from']:>26s} {w['games']:>6d} "
                  f"{w['summed_cents']:>9d} {w['summed_credits']:>8d} "
                  f"{w['coin_in_delta']:>8d} {ratio:>7.3f}  "
                  f"{','.join(f'{d}c' for d in w['denoms']) or '-'}{flag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
