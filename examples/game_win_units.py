#!/usr/bin/env python3
"""What unit is 12.5.4's game win in? Measure it, from data already stored.

WHY THIS EXISTS. `play_sessions.py` accumulates the event-derived win in
two forms: raw, and converted to cents using the cents-per-credit implied
by the game start beside it. That conversion assumes **12.5.4's game win
is in CREDITS**. The assumption rests on two pieces of evidence and
neither is decisive:

  * the only hardware record of it (2026-11-09T18:49) shows
    `credits_wagered 25` against wins of `0 / 20 / 25 / 715 / 970` --
    the same order of magnitude as the wager. In cents, a win of 20
    against a 25-credit bet would be twenty cents, which no paytable
    pays. That is real evidence, and it is circumstantial: at a 1-cent
    denomination credits and cents coincide, so it cannot tell them
    apart;
  * `rte_reconcile.py` already holds summed `game_win` against
    `total_coin_out`, a credits meter. But a tool doing something is not
    proof it is right -- if that comparison is wrong, this module
    inherits the same error.

**So it needs a multi-denomination measurement, and this takes it from
the database rather than from the wire.** Nothing here polls: play the
cabinet at two or more denominations with the poller running as usual,
then point this at the file.

THE TEST. Between two consecutive `meters_history` rows, sum the
`game_win` of every game end and compare it with the coin-out meter's
delta over the same interval:

    ratio = summed game_win / coin-out delta

    ratio ~= 1                     the win is in the METER's unit
                                   (accounting credits) -- the assumption
                                   holds
    ratio ~= the denomination      the win is in CENTS and the conversion
                                   in play_sessions.py double-counts it
    ratio stays 1 across several   decisive: credits, and not a 1-cent
      DIFFERENT denominations      coincidence

A single denomination cannot settle it. Two cannot either, if one of them
is one cent. The verdict below says which case it is looking at rather
than rounding to an answer.

WHY A WINDOW RATHER THAN ONE GAME. `--history-interval 43` writes a meter
row every 43 s while a spin finishes in under a second, so one game's
coin-out delta is not isolable. Windows are, and the same aggregation is
what `rte_reconcile.py` uses.

WHAT CAN MUDDY IT, reported rather than silently absorbed. A progressive
or attendant-paid award may move `total_jackpot` instead of coin out --
vendor's choice -- so a window containing one reads LOW on coin out
through no fault of the unit. Such windows are listed separately and
excluded from the verdict, never averaged into it.
"""
import argparse
import json
import sqlite3
import sys

GAME_START = 0x7E
GAME_END = 0x7F

# The meter the wins should land in, if they are in the meter's unit.
COIN_OUT = "c7_total_coin_out_credits"
JACKPOT = "c7_total_jackpot_credits"

# A window with less movement than this says nothing: rounding and a
# single spin's timing dominate the ratio.
MIN_WINDOW_WIN = 50
# How far a ratio may sit from 1.0 and still read as "the meter's unit".
# Generous on purpose: a game straddling a window boundary moves the
# ratio, and this question is about a factor of 100, not a factor of 1.1.
CREDITS_TOLERANCE = 0.25


def read_events(conn: sqlite3.Connection) -> list[dict]:
    """Game starts and ends with a decoded payload, oldest first."""
    rows = conn.execute(
        "SELECT occurred_at, exception_code, rte_fields FROM machine_events "
        "WHERE exception_code IN (?, ?) AND rte_fields IS NOT NULL "
        "ORDER BY occurred_at, id", (GAME_START, GAME_END)).fetchall()
    out = []
    for at, code, raw in rows:
        try:
            fields = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(fields, dict):
            out.append({"at": at, "code": int(code), "fields": fields})
    return out


def read_meters(conn: sqlite3.Connection) -> list[dict]:
    """Meter rows carrying a coin-out reading, oldest first."""
    rows = conn.execute(
        f"SELECT polled_at, {COIN_OUT}, {JACKPOT} FROM meters_history "
        f"WHERE {COIN_OUT} IS NOT NULL ORDER BY polled_at, id").fetchall()
    return [{"at": at, "coin_out": int(out),
             "jackpot": None if jp is None else int(jp)}
            for at, out, jp in rows]


def cents_per_credit(fields: dict) -> int | None:
    """The denomination a game start implies, or None.

    Derived from the event's own two fields rather than from a table:
    wager_cents / credits_wagered IS the cents per credit, and only when
    it divides exactly -- a non-integral answer means the two fields
    disagree, and a denomination inferred from a disagreement is worse
    than none.
    """
    wager, credits = fields.get("wager_cents"), fields.get("credits_wagered")
    if not isinstance(wager, int) or not isinstance(credits, int):
        return None
    if credits <= 0 or wager % credits:
        return None
    return wager // credits


def windows(events: list[dict], meters: list[dict]) -> list[dict]:
    """One entry per consecutive pair of meter rows.

    `denoms` holds every denomination seen in the window, so a window
    that spans a denomination change is visible as such instead of being
    attributed to one of them.
    """
    out = []
    for before, after in zip(meters, meters[1:]):
        inside = [e for e in events if before["at"] < e["at"] <= after["at"]]
        wins = [e["fields"]["game_win"] for e in inside
                if e["code"] == GAME_END
                and isinstance(e["fields"].get("game_win"), int)]
        denoms = {d for d in (cents_per_credit(e["fields"]) for e in inside
                              if e["code"] == GAME_START) if d is not None}
        jackpot_moved = (
            before["jackpot"] is not None and after["jackpot"] is not None
            and after["jackpot"] > before["jackpot"])
        out.append({
            "from": before["at"], "to": after["at"],
            "coin_out_delta": after["coin_out"] - before["coin_out"],
            "jackpot_delta": (None if before["jackpot"] is None
                              or after["jackpot"] is None
                              else after["jackpot"] - before["jackpot"]),
            "jackpot_moved": jackpot_moved,
            "summed_win": sum(wins), "games": len(wins),
            "denoms": sorted(denoms),
        })
    return out


def usable(window: dict) -> bool:
    """A window that can carry evidence at all."""
    return (window["games"] > 0
            and window["summed_win"] >= MIN_WINDOW_WIN
            and window["coin_out_delta"] > 0
            and not window["jackpot_moved"]
            and len(window["denoms"]) == 1)


def verdict(all_windows: list[dict]) -> tuple[str, list[str]]:
    """The answer, or an honest statement of why there is not one yet."""
    lines: list[str] = []
    good = [w for w in all_windows if usable(w)]
    skipped_jackpot = [w for w in all_windows
                       if w["jackpot_moved"] and w["games"]]
    skipped_mixed = [w for w in all_windows if len(w["denoms"]) > 1]

    if skipped_jackpot:
        lines.append(
            f"{len(skipped_jackpot)} window(s) EXCLUDED: the jackpot meter "
            f"moved in them, so coin out does not carry the whole award and "
            f"the ratio would read low through no fault of the unit.")
    if skipped_mixed:
        lines.append(
            f"{len(skipped_mixed)} window(s) EXCLUDED: more than one "
            f"denomination inside, so no single factor applies.")

    if not good:
        lines.append("NO USABLE WINDOW. Play the cabinet with the poller "
                     "running, at two or more denominations, and run this "
                     "again. A window needs at least one game end, "
                     f"{MIN_WINDOW_WIN}+ summed win, coin out moving, one "
                     "denomination and no jackpot.")
        return "NO DATA", lines

    by_denom: dict[int, list[float]] = {}
    for w in good:
        ratio = w["summed_win"] / w["coin_out_delta"]
        by_denom.setdefault(w["denoms"][0], []).append(ratio)

    lines.append("")
    lines.append(f"{'denomination':>14s} {'windows':>8s} {'mean ratio':>11s}"
                 f"  reads as")
    lines.append("  " + "-" * 56)
    reads: set[str] = set()
    for denom in sorted(by_denom):
        ratios = by_denom[denom]
        mean = sum(ratios) / len(ratios)
        if abs(mean - 1.0) <= CREDITS_TOLERANCE:
            how = "CREDITS (the meter's own unit)"
        elif denom and abs(mean - denom) <= max(CREDITS_TOLERANCE * denom, 1):
            how = f"CENTS (ratio ~= the {denom}c denomination)"
        else:
            how = "NEITHER -- look at the windows below"
        reads.add(how.split(" ")[0])
        lines.append(f"{denom:>12d}c {len(ratios):>8d} {mean:>11.3f}  {how}")

    lines.append("")
    denoms_seen = sorted(by_denom)
    if reads == {"CREDITS"} and len(denoms_seen) >= 2 and max(denoms_seen) > 1:
        # The decisive case: the ratio stayed at 1 while the denomination
        # changed, so it cannot be cents coinciding with credits.
        return "CREDITS -- DECISIVE", lines + [
            f"The ratio held at ~1 across {len(denoms_seen)} denominations "
            f"({', '.join(f'{d}c' for d in denoms_seen)}), so the win is in "
            f"the meter's unit and not cents that happen to coincide. "
            f"play_sessions.py's conversion is correct."]
    if reads == {"CREDITS"}:
        return "CREDITS -- NOT YET DECISIVE", lines + [
            "Consistent with credits, but every usable window was at "
            + (f"one denomination ({denoms_seen[0]}c)" if len(denoms_seen) == 1
               else "denominations that cannot separate the two")
            + ". At 1c, credits and cents are the same number. Play at a "
              "higher denomination and run this again."]
    if reads == {"CENTS"}:
        return "CENTS -- play_sessions.py IS WRONG", lines + [
            "The win is in cents, so converting it again by the "
            "denomination double-counts. rte_total_win_cents would be too "
            "large by the denomination factor, and rte_total_win_credits "
            "is misnamed. Both are fixable in one place; nothing else "
            "depends on the unit."]
    return "MIXED -- do not conclude anything", lines + [
        "Different denominations disagree about the unit, which no single "
        "convention explains. Read the windows before changing any code."]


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
        events = read_events(conn)
        meters = read_meters(conn)
    except sqlite3.OperationalError as e:
        print(f"{args.db} is not a gateway database, or is from before the "
              f"RTE fields existed: {e}")
        return 2
    finally:
        conn.close()

    ends = [e for e in events if e["code"] == GAME_END]
    starts = [e for e in events if e["code"] == GAME_START]
    print(f"GAME WIN UNITS, from {args.db}")
    print(f"  {len(starts)} game start(s), {len(ends)} game end(s) with a "
          f"payload, {len(meters)} meter row(s)")
    if not ends:
        print("  No game end carried a payload. That needs --rte: without "
              "it an exception is a bare code with no 12.5.x data at all, "
              "which is the whole reason RTE exists.")
        return 1

    found = windows(events, meters)
    answer, lines = verdict(found)
    for line in lines:
        print(f"  {line}" if line else "")
    print()
    print(f"  VERDICT: {answer}")

    if args.show_windows:
        print()
        print(f"  {'from':>26s} {'games':>6s} {'win':>8s} "
              f"{'coin out':>9s} {'ratio':>7s}  denoms")
        for w in found:
            ratio = (w["summed_win"] / w["coin_out_delta"]
                     if w["coin_out_delta"] else float("nan"))
            flag = "" if usable(w) else "  (excluded)"
            print(f"  {w['from']:>26s} {w['games']:>6d} {w['summed_win']:>8d} "
                  f"{w['coin_out_delta']:>9d} {ratio:>7.3f}  "
                  f"{','.join(f'{d}c' for d in w['denoms']) or '-'}{flag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
