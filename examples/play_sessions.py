#!/usr/bin/env python3
"""Play sessions and a money ledger, both write-once, both drained.

WHY THIS EXISTS AT ALL. Win/loss per player is conventionally computed
from real-time event data -- the game-start and game-end exceptions --
and that stream is the one that goes missing: SAS allows a single
pending exception per machine, so a poll loop that falls behind loses
events, and the gaps can be long. Meter deltas are the durable answer,
because a meter is a level and a level cannot be missed, only read late.
This module records those levels at the boundaries that matter, and
keeps the event-derived figures beside them as a second witness rather
than as the source of truth.

WHY THIS IS A SEPARATE MODULE. The operator's instruction when he agreed
the design was *"Poller is perfect right now, everything is working in
harmony, drain priority and drain fast are working as they are supposed
to be. Session is something that we want to keep as accurate as possible
without sacrificing any other components."* So the rules live here, get
tested here, and touch `sql_poll_logger.py` at one call site. Nothing in
this file polls the machine.

THE CONSTRAINT THAT DECIDED THE SHAPE. A drained row is WRITE-ONCE, in
three independent places:

  * the drain selects `WHERE synced_at IS NULL` and the ACK stamps it
    (`gateway/client.py:414`, `:576`), so a row inserted at session OPEN
    is drained and stamped DURING the session;
  * the server's upsert sets only the epoch on a conflict -- the stored
    row body is NOT in its SET -- so the first version of a row is the
    only version the server can ever hold. (A replayed frame must not
    rewrite history, which is why it is built that way.)
  * retention deletes aged from the ACK, not from the row
    (`db_maintain.py:570`).

So one `play_sessions` row holding both boundaries cannot work: the close
would never leave the gateway. **A fact that can change after it is first
written is two rows, never one row and an UPDATE.**

NO BOUNDARY EVER POLLS. Operator, 2026-12-01: *"Snapshots for c7 will be
the last polled values, we won't poll again. The differences will be
small enough to ignore. The reason behind not polling again is to not to
jeopardize ticket in, ticket out and other essential movements."* A
boundary therefore reads `meters_current` -- one row, rewritten in place,
never drained -- and adds nothing to the wire. This is not only his
preference, it is the only safe option: a cycle carrying a full C-7 sweep
measured 16.8 s (`sql_poll_logger.py:8938`) and SAS 15.7 gives a system
validation request TEN seconds, so an on-demand sweep inside a cashout
would cause the very handpay this gateway exists to prevent.

FULL C-7, NO OMISSION. Operator: *"We won't omit or ignore any columns
from c7 table. Always full data."* All 154 `c7_*` columns are carried.
The other 105 meter columns (`sm_`, `lp19_`, `lp1c_`, `lp50_`) are NOT,
and that is not an omission from C-7: they restate C-7's own meters
through different long polls and can legitimately disagree, which is why
`C7_VERIFY_PAIRS` exists. His rule settles which wins -- *"all the other
meter polls are fallback"* -- so a fallback fills the C-7 column and
`meters_source` names the poll it came from.

TIMESTAMPS ON EVERY ROW. Operator: *"Timestamps (now) on every data row
will always be useful."* Every row here carries `occurred_at` (when the
thing happened) AND `recorded_at` (when this row was written) AND
`meters_polled_at` (when the snapshot beside it was read from the
machine). The third is not decoration: it is the only way a reader can
tell a genuine zero-wager session from one whose two boundaries were
taken from the SAME sweep, which happens when a session opens and closes
inside one cycle or across a drain.

DURATIONS ARE MONOTONIC. Timer_Out and the parked-machine timer measure
elapsed time, and this repository measures durations on `time.monotonic`
(SAS 12.2 lease timing; `gateway/client.py` throughout). Wall-clock
subtraction would fold a clock step into the measurement, and
`gateway/machine.py:136` already carries a guard for a gateway whose
clock stepped backwards.
"""
from __future__ import annotations

import dataclasses
import json
import datetime
import sqlite3
import time

# --- what a snapshot is ------------------------------------------------------

def snapshot_fields(conn: sqlite3.Connection) -> tuple[str, ...]:
    """The snapshot columns, READ FROM THE DATABASE rather than a global.

    This was a module-level tuple set by install_schema(), and that was
    wrong in a way a single-database poller could never show: two
    connections in one process fought over it, so whichever installed
    last decided the column list for both. It surfaced when two test
    files ran together — one with a four-column stand-in, one with the
    real 154 — and eleven tests that passed alone failed as a pair. In
    production there is one database and the bug was invisible, which is
    exactly the kind that survives.

    Reading the schema makes the answer a property of the DATABASE, so it
    cannot be wrong, cannot drift from the table it describes, and
    doubles as the "are sessions switched on here?" test: an empty tuple
    means the table does not exist.

    It is a PRAGMA against SQLite's in-memory schema, so it costs
    microseconds against a 170-column INSERT.
    """
    try:
        return tuple(
            row[1] for row in conn.execute(
                "PRAGMA table_info(play_session_events)")
            if str(row[1]).startswith("c7_"))
    except sqlite3.Error:
        return ()

# `kind` on a session row. A session is the rows sharing a session_seq;
# `session_seq` is the GROUPING key and must never carry a unique index --
# a session has many rows, and a card can go out and come back in.
#
# reserve_on / reserve_off are MACHINE-level and are written whether or
# not a session is open: a reserved cabinet with zero credit still needs
# the server's reminder. So they carry session_seq NULL, which is why the
# column is nullable rather than living in a table of its own -- the
# ledger already established that pattern, because money can move with no
# session (an attendant paying a jackpot on an idle machine).
SESSION_KINDS = ("open", "close", "card_in", "card_out", "split",
                 "reserve_on", "reserve_off")

# `movement` on a ledger row. The operator was explicit about the last
# two: "Aft in and out are money move."
MONEY_MOVEMENTS = ("bill_in", "ticket_in", "ticket_out", "handpay",
                   "jackpot", "aft_in", "aft_out")

# The movements that bring money ON to the machine, and therefore OPEN a
# session when none is open. One of the operator's two open triggers
# (2026-12-02): *"a parked machine won't have money in, not games played.
# What else will trigger a new session to start?"* -- the answer being
# nothing else, and certainly not credit standing on the machine.
MONEY_IN_MOVEMENTS = ("bill_in", "ticket_in", "aft_in")

# Where a snapshot came from. Never a guess: a boundary that no poll could
# answer is UNAVAILABLE with every meter NULL, which is the operator's own
# rule -- "i prefer false refusal than falsely accepting an outcome
# unknown" -- applied to a meter read.
SOURCE_C7 = "c7"
SOURCE_UNAVAILABLE = "unavailable"

# `origin` on a ledger row: where the row came from, which decides how far
# a reader may trust its TIME and its segment. Never how far to trust its
# AMOUNT -- every origin below carries an exact amount.
#
#   a table name    derived from that table's own row, live. The amount and
#                   the moment are both the machine's.
#   recovered       the event arrived AFTER the fact, read back from the
#                   machine's own ticket history. NOT "printed while the
#                   poller was down" -- the operator corrected that on
#                   2026-12-02: on these floors a machine cannot validate
#                   a ticket itself and is not set to print without a
#                   validation number from the server or the gateway's
#                   pool, so with nothing polling the cashout LOCKS UP AS
#                   A HANDPAY instead. What this really carries is a
#                   ticket printed while a PREVIOUS gateway was live, read
#                   back after the unit was replaced -- the 2026-11-30
#                   swap recovered 31 that way. occurred_at is the
#                   ticket's own time, but the snapshot and segment_seq
#                   are NOW, so the row is true about the money and WRONG
#                   about where the boundary sits. Fable's suggestion 4:
#                   never take a segment delta across one.
#                   AND THE CONSEQUENCE: a cashout during a gap is a
#                   HANDPAY the event path never saw, so it is the meter
#                   net's to find, not the ticket backfill's.
#   meter_delta     no event was seen at all; the movement was inferred
#                   from a money meter changing more than the ledger
#                   explains. Amount exact, time only as fine as the sweep.
#                   Same caution as `recovered`.
ORIGIN_RECOVERED = "recovered"
ORIGIN_METER_DELTA = "meter_delta"
# The origins whose TIME is not the event's own, so a reader must not treat
# them as a live segment boundary.
UNTIMED_ORIGINS = (ORIGIN_RECOVERED, ORIGIN_METER_DELTA)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# --- the schema --------------------------------------------------------------

def schema(c7_fields: tuple[str, ...]) -> str:
    """The DDL, built from the poller's OWN C-7 column list.

    Taking the list as an argument rather than importing it keeps this
    module testable without loading a 12,000-line poller, and makes it
    impossible for the snapshot columns to drift from `meters_current`.
    """
    snap = ",\n    ".join(f"{f} INTEGER" for f in c7_fields)
    return f"""
CREATE TABLE IF NOT EXISTS play_session_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- The GROUPING key, not a unique one: many rows share it.
    -- (db_instance_id, session_seq) identifies a session globally, and
    -- db_instance_id is already on every drained frame. client_id is
    -- deliberately NOT part of it: it changes when a gateway is
    -- re-commissioned, which would silently re-number live sessions.
    --
    -- NULLABLE: reserve_on / reserve_off are facts about the MACHINE and
    -- are written with no session open.
    session_seq INTEGER,
    -- THE SEGMENT. Operator, 2026-12-02: "money inserted, game played; it
    -- is one session until next money movement", and "Sessions will have
    -- segments. Each segment will be noted in the table with c7". A
    -- segment runs from a money movement, through the games played, to
    -- the next money movement -- and money movements with NO GAME between
    -- them are one boundary, so ten bills fed in a row are one segment,
    -- not ten.
    --
    -- It is the unit of ATTRIBUTION: one segment can be reassigned to
    -- another customer and its neighbours keep their figures. The session
    -- stays the unit of a visit.
    --
    -- MACHINE-LEVEL and monotonic, like session_seq, NOT reset per
    -- session. Two reasons: a money movement with no session open is
    -- still a real boundary and still needs a number, and a session opens
    -- on the credit a bill CAUSED, so per-session numbering would have to
    -- settle which of the two rows came first. Group by session_seq to
    -- get a session's segments.
    segment_seq INTEGER,
    kind TEXT NOT NULL,
    -- occurred_at is FIRST in gateway/machine.py's TIME_COLUMNS, so the
    -- server resolves this row's epoch from it without being told.
    occurred_at TEXT NOT NULL,
    -- When this row was written, which is not always when the thing
    -- happened: a close row is written at the close, but its snapshot may
    -- be older. Operator: "Timestamps (now) on every data row will
    -- always be useful."
    recorded_at TEXT NOT NULL,
    epoch_id INTEGER,
    -- A convenience link to the full meter row while that row exists. It
    -- is NOT load-bearing: the snapshot below is in this row, so nothing
    -- here points at anything retention can delete.
    meters_id INTEGER,
    meters_source TEXT NOT NULL,
    -- WHEN the snapshot was read FROM THE MACHINE. The one column that
    -- distinguishes a real zero-wager session from two boundaries taken
    -- from the same sweep.
    meters_polled_at TEXT,
    credit INTEGER,
    -- The card the gateway SAW. No customer id ever reaches a gateway:
    -- card -> customer is the server's lookup, which is what makes
    -- S-23/S-28 reattribution reversible.
    card_number TEXT,
    -- THE CARD COLUMNS, written now so the reader drops in without a
    -- migration (operator, 2026-12-02: "Although we don't have a card
    -- reader installed yet, please write card inserted, card removed,
    -- card id, card in/card out statuses columns").
    --
    -- ALL FOUR ARE FACTS ABOUT THIS ROW'S INSTANT, which is what lets
    -- them sit on a write-once row at all:
    --
    --   card_number    the card id SEEN. NULL = none present. Never a
    --                  customer id: card -> customer is the server's
    --                  lookup, which is what keeps reattribution
    --                  reversible and keeps a floor gateway holding no
    --                  customer data.
    --   card_present   0 or 1 AS OF THIS ROW. Immutable because it
    --                  describes a moment, not a state that must later
    --                  be corrected.
    --   card_in_at     when the card now present was inserted, carried
    --                  forward from the working table.
    --   card_out_at    set ONLY on the row that observes the removal,
    --                  where it equals occurred_at. An earlier row
    --                  cannot know a future removal, and a drained row
    --                  can never be updated to add one -- which is also
    --                  why the card_in / card_out ROWS exist beside
    --                  these columns rather than instead of them.
    --
    -- With no reader fitted, card_present is 0 on every row and the rest
    -- are NULL. That is a complete and honest record, not a stub.
    card_present INTEGER,
    card_in_at TEXT,
    card_out_at TEXT,
    -- WHERE THIS ROW SITS in the gateway's own record of sessions and
    -- money -- one sequence shared with the other drained table, so the
    -- server can merge the two in the order the gateway wrote them. See
    -- `record_counter` for why neither recorded_at nor id can do it.
    --
    -- NULLABLE only because of rows written before 2026-12-03. Those are
    -- lab rows: sessions were off by default on every floor gateway until
    -- that day. NULL means "before the counter existed", and the
    -- migration fills it in for any such row that had not yet drained.
    record_number INTEGER,
    -- Which numbered rule in the spec decided this row. Without it S-28
    -- (never auto-reassign known to unknown) cannot be audited.
    rule TEXT,
    -- The parameter set the rule was decided under. Without it a session
    -- closed by Timer_Out cannot be audited after Timer_Out changes.
    params_version INTEGER,
    -- Frozen on the CLOSE row, read off the working table. A session
    -- spanning a comms gap has a correct delta and an incomplete event
    -- list, and a report must be able to say so.
    spans_gap_seconds REAL,
    epochs_spanned INTEGER,
    -- RTE, ACCUMULATED INTO THE SEGMENT (operator, 2026-12-02: "Let's
    -- accumulate RTE wager and win into the segment").
    --
    -- WHY HERE RATHER THAN READ FROM machine_events. The RTE payload
    -- lives in machine_events.rte_fields, which this gateway prunes at
    -- 72 HOURS while the segments live 30 days -- so ON THE GATEWAY the
    -- raw events are gone long before the segment is.
    --
    -- CORRECTED by Fable, 2026-12-02, and worth stating because the
    -- stronger version of this claim is wrong: machine_events HAS id and
    -- synced_at, so it drains, and the server's ingest prunes nothing.
    -- The server can reconcile against raw events at any age, and will
    -- have to for the hand-cut ranges the operator wants cut at an event
    -- id. Accumulating here is still right for two other reasons: the
    -- gateway aligns events to segments for FREE, where the server would
    -- be matching timestamps, and it gives the gateway its own record
    -- for disaster recovery.
    --
    -- NAMED `rte_total_*` ON PURPOSE, matching c7_total_coin_in_credits:
    -- in this schema a "total" column is a CUMULATIVE METER that a
    -- reader SUBTRACTS, never a per-segment sum. The names were
    -- originally rte_wager_cents / rte_win_cents, and the risk that
    -- forced the rename is a money risk rather than a tidiness one --
    -- these figures feed loyalty, a cumulative total misread as a
    -- segment sum is far TOO LARGE, and over-rewarding customers from a
    -- wrong RTE figure is the exact failure the operator has already
    -- lived through. A misreading had to be made impossible at the point
    -- of use, not merely documented somewhere else.
    --
    -- These are CUMULATIVE running totals, exactly like the C-7 meters
    -- beside them -- NOT per-segment sums. So one rule reads both:
    --
    --     segment N's figure = row(N+1).<col> - row(N).<col>
    --
    -- which is also why a lost row costs the two segments it bounded
    -- rather than every segment after it, and why a missed reset cannot
    -- corrupt the series. The baseline is gateway-local and restarts when
    -- the database is recreated, like row ids and session_seq; deltas do
    -- not care.
    rte_total_games INTEGER,
    rte_total_wager_cents INTEGER,
    -- Raw 12.5.4 game win, in CREDITS. Kept unconverted because that is
    -- the unit the payout meters are in -- rte_reconcile.py already holds
    -- summed game_win against total_coin_out -- so this is the one that
    -- compares like with like.
    rte_total_win_credits INTEGER,
    -- The same wins in money. 12.5.4 carries NO denomination, so this is
    -- converted using the cents-per-credit implied by the most recent game
    -- START, and a win with none known is left out of it and counted
    -- below instead of being guessed at.
    rte_total_win_cents INTEGER,
    rte_total_wins_unconverted INTEGER,
    -- OVER-MAX BETS.
    --
    -- A wager larger than the selected game's configured max bet is
    -- either a cabinet fault or a tampered configuration, and either way
    -- it is not a wager the paytable can produce -- so any loyalty
    -- computed from it is wrong, in the customer's favour. Cumulative
    -- like the rest, so a segment's count is a subtraction;
    -- rte_total_overmax_credits carries the summed EXCESS, which is what
    -- a reviewer needs to size the error.
    rte_total_overmax_games INTEGER,
    -- The excess in GAME credits, raw.
    rte_total_overmax_credits INTEGER,
    -- The same excess in MONEY, converted at the moment of the bet with
    -- that game's own denomination -- because the factor changes per game
    -- on a multi-denom cabinet, so converting a summed credit figure
    -- afterwards is not possible. Requested by Fable 2026-12-02: loyalty
    -- is computed in money, and only the EXCESS is left out of the points
    -- (operator: "Only the excess"), so a 12-credit bet against a
    -- 10-credit maximum still earns on 10.
    rte_total_overmax_cents INTEGER,
    synced_at TEXT,
    {snap}
);
CREATE INDEX IF NOT EXISTS ix_pse_session
    ON play_session_events (session_seq);
CREATE INDEX IF NOT EXISTS ix_pse_undrained
    ON play_session_events (id) WHERE synced_at IS NULL;

CREATE TABLE IF NOT EXISTS money_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    movement TEXT NOT NULL,
    -- Cents, always, and from the EVENT rather than from a meter delta.
    -- A snapshot taken one cycle later must never become the amount.
    amount_cents INTEGER,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    epoch_id INTEGER,
    -- The session this movement fell inside, if one was open. NULL is a
    -- real answer: money can move with no session (an attendant paying a
    -- jackpot on an idle machine).
    session_seq INTEGER,
    -- The segment this movement BOUNDS. Decided at INSERT and never
    -- changed, so the row stays write-once: the same number as the
    -- previous ledger row when no game has been played since it,
    -- otherwise the next number. See play_session_events.segment_seq.
    segment_seq INTEGER,
    -- Whatever identifies the movement in its own table: a validation
    -- number, an AFT transaction id, a handpay row id. Free text because
    -- the five source tables have five shapes.
    -- WHERE THIS ROW SITS in the gateway's own record of sessions and
    -- money -- one sequence shared with the other drained table, so the
    -- server can merge the two in the order the gateway wrote them. See
    -- `record_counter` for why neither recorded_at nor id can do it.
    --
    -- NULLABLE only because of rows written before 2026-12-03. Those are
    -- lab rows: sessions were off by default on every floor gateway until
    -- that day. NULL means "before the counter existed", and the
    -- migration fills it in for any such row that had not yet drained.
    record_number INTEGER,
    reference TEXT,
    -- Which of the five existing tables, or which exception, this row was
    -- derived from -- so the ledger never becomes an unexplained second
    -- opinion about money.
    origin TEXT,
    meters_id INTEGER,
    meters_source TEXT NOT NULL,
    meters_polled_at TEXT,
    credit INTEGER,
    -- RTE, ACCUMULATED INTO THE SEGMENT (operator, 2026-12-02: "Let's
    -- accumulate RTE wager and win into the segment").
    --
    -- WHY HERE RATHER THAN READ FROM machine_events. The RTE payload
    -- lives in machine_events.rte_fields, which this gateway prunes at
    -- 72 HOURS while the segments live 30 days -- so ON THE GATEWAY the
    -- raw events are gone long before the segment is.
    --
    -- CORRECTED by Fable, 2026-12-02, and worth stating because the
    -- stronger version of this claim is wrong: machine_events HAS id and
    -- synced_at, so it drains, and the server's ingest prunes nothing.
    -- The server can reconcile against raw events at any age, and will
    -- have to for the hand-cut ranges the operator wants cut at an event
    -- id. Accumulating here is still right for two other reasons: the
    -- gateway aligns events to segments for FREE, where the server would
    -- be matching timestamps, and it gives the gateway its own record
    -- for disaster recovery.
    --
    -- NAMED `rte_total_*` ON PURPOSE, matching c7_total_coin_in_credits:
    -- in this schema a "total" column is a CUMULATIVE METER that a
    -- reader SUBTRACTS, never a per-segment sum. The names were
    -- originally rte_wager_cents / rte_win_cents, and the risk that
    -- forced the rename is a money risk rather than a tidiness one --
    -- these figures feed loyalty, a cumulative total misread as a
    -- segment sum is far TOO LARGE, and over-rewarding customers from a
    -- wrong RTE figure is the exact failure the operator has already
    -- lived through. A misreading had to be made impossible at the point
    -- of use, not merely documented somewhere else.
    --
    -- These are CUMULATIVE running totals, exactly like the C-7 meters
    -- beside them -- NOT per-segment sums. So one rule reads both:
    --
    --     segment N's figure = row(N+1).<col> - row(N).<col>
    --
    -- which is also why a lost row costs the two segments it bounded
    -- rather than every segment after it, and why a missed reset cannot
    -- corrupt the series. The baseline is gateway-local and restarts when
    -- the database is recreated, like row ids and session_seq; deltas do
    -- not care.
    rte_total_games INTEGER,
    rte_total_wager_cents INTEGER,
    -- Raw 12.5.4 game win, in CREDITS. Kept unconverted because that is
    -- the unit the payout meters are in -- rte_reconcile.py already holds
    -- summed game_win against total_coin_out -- so this is the one that
    -- compares like with like.
    rte_total_win_credits INTEGER,
    -- The same wins in money. 12.5.4 carries NO denomination, so this is
    -- converted using the cents-per-credit implied by the most recent game
    -- START, and a win with none known is left out of it and counted
    -- below instead of being guessed at.
    rte_total_win_cents INTEGER,
    rte_total_wins_unconverted INTEGER,
    -- OVER-MAX BETS.
    --
    -- A wager larger than the selected game's configured max bet is
    -- either a cabinet fault or a tampered configuration, and either way
    -- it is not a wager the paytable can produce -- so any loyalty
    -- computed from it is wrong, in the customer's favour. Cumulative
    -- like the rest, so a segment's count is a subtraction;
    -- rte_total_overmax_credits carries the summed EXCESS, which is what
    -- a reviewer needs to size the error.
    rte_total_overmax_games INTEGER,
    -- The excess in GAME credits, raw.
    rte_total_overmax_credits INTEGER,
    -- The same excess in MONEY, converted at the moment of the bet with
    -- that game's own denomination -- because the factor changes per game
    -- on a multi-denom cabinet, so converting a summed credit figure
    -- afterwards is not possible. Requested by Fable 2026-12-02: loyalty
    -- is computed in money, and only the EXCESS is left out of the points
    -- (operator: "Only the excess"), so a 12-credit bet against a
    -- 10-credit maximum still earns on 10.
    rte_total_overmax_cents INTEGER,
    synced_at TEXT,
    {snap}
);
CREATE INDEX IF NOT EXISTS ix_money_undrained
    ON money_events (id) WHERE synced_at IS NULL;
-- A SECOND WRITE OF THE SAME MOVEMENT MUST BE IMPOSSIBLE (Fable's
-- suggestion 3, and it is the one that would have shipped a money bug).
-- ticket_out_history is INSERT OR IGNORE *because the same ticket is read
-- more than once* -- the buffer is re-read on every drain and on
-- recovery. Without this index a restart would not only double the money,
-- it would advance segment_seq on the duplicate and invent a boundary
-- that never existed.
--
-- WHERE reference IS NOT NULL because some movements have no natural key:
-- a meter-delta row (origin 'meter_delta') is a residual, not an event,
-- and two of them in different sweeps are two real findings.
CREATE UNIQUE INDEX IF NOT EXISTS ux_money_reference
    ON money_events (movement, reference) WHERE reference IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_money_session
    ON money_events (session_seq);

-- NOT DRAINED, and that is the point. It has no synced_at, so
-- collect_events never sees it and retention never prunes it -- the
-- meters_current pattern. It may be UPDATEd freely BECAUSE it never
-- leaves the gateway, which is exactly what the drained tables cannot do.
CREATE TABLE IF NOT EXISTS session_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    session_seq INTEGER,
    opened_at TEXT,
    open_event_id INTEGER,
    card_number TEXT,
    card_in_at TEXT,
    last_credit INTEGER,
    -- Monotonic readings, not wall clock: these measure DURATION.
    last_activity_mono REAL,
    zero_credit_since_mono REAL,
    opened_mono REAL,
    -- Running totals frozen onto the close row.
    gap_seconds REAL NOT NULL DEFAULT 0.0,
    epochs_seen TEXT,
    params_version INTEGER,
    updated_at TEXT
);

-- THE SEGMENT COUNTER, and the games-played mark that decides when it
-- advances. Separate from session_state because a segment outlives any
-- one session: money can move with no session open, and the number must
-- not restart when a session does.
-- MACHINE-LEVEL state, and the reason it is not in `session_state` is
-- the bug it exists to fix. `close_session` writes a BLANK `Live` row, so
-- anything kept there is wiped the moment a session closes -- and a
-- games-played baseline that resets at every close would read the next
-- cycle's unchanged meter as movement and open a session again
-- immediately. That loop is exactly what the operator asked to have
-- fixed (2026-12-02, via Fable: credit 500 untouched for 2000 s produced
-- 13 actions and sessions 1, 2, 3...). This row survives every open and
-- every close, and nothing in the session rules may blank it.
CREATE TABLE IF NOT EXISTS activity_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    -- The C-7 games-played meter as of the LAST CYCLE, open or closed.
    -- NULL means no cycle has read it yet, which is not movement: the
    -- first reading becomes the baseline and triggers nothing. A gateway
    -- that starts beside a machine mid-play must not invent a session
    -- out of a number it is seeing for the first time.
    last_games_played INTEGER,
    -- The parameter version the rules last ran with, kept here so a
    -- money-in open stamps the same version the cycle rules use.
    -- `record_movement` is called from the money paths, which hold no
    -- SessionParams of their own.
    params_version INTEGER,
    -- THE CARD PHYSICALLY IN THE READER, session or no session, with the
    -- moment it went in. Here rather than on `session_state` for the same
    -- reason as the baseline: that row is blanked at every close, and a
    -- card does not come out of the reader because a timer expired.
    --
    -- WHY IT IS NEEDED AT ALL, operator 2026-12-02: *"customer removes
    -- their card leave the machine below low threshold, that customer
    -- might come back and reinsert their card. This action will not
    -- trigger a session yet, only if card is in and there's money in and
    -- card is same as the previous session, then the leftover credits are
    -- claimed."* The card goes in BEFORE the money, so without this the
    -- session the money opens carries card_number NULL -- measured, and
    -- the carve-out could never have fired.
    card_number TEXT,
    card_in_at TEXT,
    -- THE GAMES COUNT WHEN A RESERVE BEGAN, or NULL when none is
    -- standing. The idle-timer hold ends only on play that postdates
    -- this mark, never on play that merely arrived in the same cycle.
    --
    -- Operator, 2026-12-05: *"a session open when a cabinet is reserved
    -- never closes by any timer. It can be reserved for days if
    -- necessary."* The mark is what keeps that true while still letting
    -- the timers resume once the attendant has cleared the reserve --
    -- which SAS never tells the gateway about, and which the poller's
    -- own sticky flag deliberately never un-sets.
    reserve_games_mark INTEGER,
    -- WHICH CABINET EACH OF THE TWO PER-CABINET VALUES ABOVE BELONGS TO.
    -- The same guard as `segment_state.baseline_epoch`, and this row was
    -- simply missed when that one was written. A gateway carries its
    -- database across a swap, so a value taken against 247 is still
    -- sitting here when 244 is wheeled into the same slot.
    --
    -- MEASURED 2026-12-03, both of them, on this build:
    --
    --   * a reserve marked at games 50,000 on 247 still held on 244 at
    --     games 900. `_reserve_is_over` compares the live count against
    --     the mark, so 244 would have had to play 50,001 games of its
    --     own before ANY idle timer could close a session on it. The
    --     operator's *"days if necessary"* is about a RESERVED cabinet;
    --     a cabinet that has left the floor is not a reserved one.
    --   * the card recorded as standing in the reader belonged to a
    --     cabinet that is no longer connected, so it cannot be in this
    --     one's reader whatever became of the customer holding it.
    --
    -- TWO COLUMNS AND NOT ONE, which is the whole point. A single
    -- row-level stamp would be refreshed by whichever value was written
    -- last: a card inserted on 244 would relabel 247's reserve mark as
    -- 244's and freeze the timers all over again. A stamp is only ever
    -- true of the value it was taken with.
    --
    -- `last_games_played` deliberately has no stamp. It is self-righting:
    -- movement there is STRICTLY GREATER, so a lower reading becomes the
    -- new baseline rather than movement, and a higher one can only make
    -- `played` true for the single cycle in which A3 closes the session
    -- anyway.
    reserve_epoch INTEGER,
    card_epoch INTEGER,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS segment_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    segment_seq INTEGER NOT NULL,
    -- The C-7 games-played meter as it stood at the last segment
    -- boundary. "A game was played" is THIS MOVING -- not a credit
    -- change, which a cashout also causes, and not RTE, because the
    -- operator wants RTE reconciled AGAINST this later and a measure
    -- that depends on RTE cannot check RTE.
    games_at_boundary INTEGER,
    -- THE OTHER TWO PLAY METERS at the same boundary, added 2026-12-02 on
    -- the operator's instruction that the test should read the C-7 deltas
    -- and not only the games counter. Separate columns rather than a
    -- blob, so a reader can see each mark and a migration can add the
    -- next one. See PLAY_METERS for what is in and what is kept out.
    coin_in_at_boundary INTEGER,
    coin_out_at_boundary INTEGER,
    -- WHICH MACHINE EPOCH EVERY BASELINE ON THIS ROW BELONGS TO, and it
    -- is here because of a gateway SWAP.
    --
    -- The operator asked on 2026-12-05 what happens when a working
    -- gateway is swapped between two cabinets. Run, not reasoned: the
    -- session CLOSES correctly on A3 and both its rows name their own
    -- epoch -- but the gateway keeps its own database, so every baseline
    -- on this row was still the PREVIOUS cabinet's. Differencing a new
    -- cabinet's lifetime meters against them produced, on the first cycle
    -- after a swap to a busier machine, a single `meter_delta` bill_in of
    -- **324,000 credits that never moved**.
    --
    -- `reconcile_to_meters` already refuses to difference against nothing
    -- on the first sweep of a run, for exactly this reason: *"a delta
    -- from zero would invent the machine's whole life as one movement"*.
    -- A new epoch is the same situation and was not treated as one. A
    -- RAM clear opens an epoch too, so this covers that as well.
    baseline_epoch INTEGER,
    -- The RTE accumulators. Freely updated, because this table is never
    -- drained; the drained rows take a copy at insert and never change.
    -- NULLABLE, and NULL until RTE is known to be running. Fable's
    -- condition 3, and it is right: a zero must mean "RTE ran and saw no
    -- game", never "nobody was counting". They are armed to 0 by
    -- install_schema(rte_enabled=True) and stay NULL otherwise, so every
    -- row copied from them says which of the two it was.
    rte_total_games INTEGER,
    rte_total_wager_cents INTEGER,
    rte_total_win_credits INTEGER,
    rte_total_win_cents INTEGER,
    rte_total_wins_unconverted INTEGER,
    rte_total_overmax_games INTEGER,
    -- The excess in GAME credits, raw.
    rte_total_overmax_credits INTEGER,
    -- The same excess in MONEY, converted at the moment of the bet with
    -- that game's own denomination -- because the factor changes per game
    -- on a multi-denom cabinet, so converting a summed credit figure
    -- afterwards is not possible. Requested by Fable 2026-12-02: loyalty
    -- is computed in money, and only the EXCESS is left out of the points
    -- (operator: "Only the excess"), so a 12-credit bet against a
    -- 10-credit maximum still earns on 10.
    rte_total_overmax_cents INTEGER,
    -- The max bet the over-max check compares against, and where it came
    -- from. Written by the poller's cycle, the only place that knows BOTH
    -- the selected game (a meter) and the configuration (an interrogation
    -- row). NULL means no check is possible and none is made: a wager is
    -- never called excessive against a limit nobody read.
    max_bet INTEGER,
    max_bet_game INTEGER,
    max_bet_source TEXT,
    -- The over-max count as of the last warning printed, so the warning
    -- fires when it MOVES rather than on every cycle for ever after the
    -- first one. A line repeated two thousand times a day is a line
    -- nobody reads, and this project has already learned that a noisy
    -- guard is a guard that gets switched off.
    overmax_warned_at_count INTEGER,
    -- The money meters as they stood at the last reconciliation, as
    -- JSON, so the next one can take a difference. Here rather than in a
    -- table of its own because it is one row that is rewritten, and this
    -- table is the one that never drains.
    meters_at_check TEXT,
    meters_at_check_at TEXT,
    -- Cents per credit, from the most recent game START. Derived
    -- arithmetically from two fields the event already carries
    -- (wager_cents / credits_wagered) rather than from a denomination
    -- table, so this module holds no second copy of a fact saspy owns --
    -- and needs no import from it.
    cents_per_credit INTEGER,
    updated_at TEXT
);

-- The session number counter. Separate from the state row so that a
-- session number is never reused after a state row is cleared.
CREATE TABLE IF NOT EXISTS session_counter (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_seq INTEGER NOT NULL
);

-- ONE SEQUENCE ACROSS BOTH DRAINED TABLES: where a row sits in the
-- gateway's own record of sessions and money (2026-12-03).
--
-- NOT CALLED AN EVENT ID, deliberately: that name already means the
-- machine's own events, which is what a hand-cut range refers to, and two
-- numbering schemes under one name is how a range gets cut on the wrong
-- one.
--
-- IT IS NOT A CONVENIENCE. Ordering the two tables against each other had
-- no correct answer before this:
--
--   * `recorded_at` is the CYCLE's timestamp, computed once in `on_cycle`
--     and passed to everything it calls, so every row one cycle writes
--     carries the IDENTICAL string. Measured 2026-12-03: a cycle in which
--     a bill opened a session and a ticket was ledgered produced 3 rows
--     and ONE distinct recorded_at.
--   * `id` cannot break the tie either, because the two tables have
--     INDEPENDENT autoincrement sequences -- money_events id 1 and
--     play_session_events id 1 are both first.
--   * and `recorded_at` is WALL CLOCK, which the operator syncs from the
--     server every 24 hours, so it can step BACKWARDS between cycles. A
--     sort on it can invert rows whose write order was never in doubt.
--
-- So this is the gateway's own answer to "in what order did these
-- happen", and the server no longer has to guess it.
CREATE TABLE IF NOT EXISTS record_counter (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_record INTEGER NOT NULL
);
"""


def _migrate_record_numbers(conn: sqlite3.Connection) -> None:
    """Add `record_number` to a database that predates it, and fill it in
    for rows that have NOT yet drained.

    **BACKFILLING AN UNDRAINED ROW IS NOT A WRITE-ONCE VIOLATION.** The
    rule is that a drained row is sent once and never again, so a fact
    that changes afterwards becomes another row. A row that has not been
    sent has told nobody anything yet. Drained rows are left NULL, because
    changing one would contradict the only promise this design makes.

    The backfill order reproduces the tie-break Fable's reader already
    uses -- ledger before session row at the same instant -- so the
    numbers agree with the order the server had already inferred.
    """
    tables = ("money_events", "play_session_events")
    for table in tables:
        try:
            have = {row[1] for row in conn.execute(
                f"PRAGMA table_info({table})")}
        except sqlite3.Error:
            return
        if not have:
            return
        if "record_number" not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN "
                         f"record_number INTEGER")
    pending = []
    for priority, table in enumerate(tables):      # money first on a tie
        for rid, recorded in conn.execute(
                f"SELECT id, recorded_at FROM {table} "
                f"WHERE record_number IS NULL AND synced_at IS NULL "
                f"ORDER BY id"):
            pending.append((recorded, priority, rid, table))
    if not pending:
        return
    pending.sort()
    for _recorded, _priority, rid, table in pending:
        conn.execute(f"UPDATE {table} SET record_number = ? WHERE id = ?",
                     (_take_record(conn), rid))


def install_schema(conn: sqlite3.Connection, c7_fields,
                   rte_enabled: bool = False) -> None:
    """Create the tables and remember the snapshot column list.

    `rte_enabled` ARMS the RTE accumulators at zero. Left False they stay
    NULL for ever, and so does every row copied from them -- which is the
    difference between "RTE ran and saw no game" and "nobody was
    counting". Without that distinction a segment with no RTE at all
    would read as a segment in which nothing was played, and anything
    computed from it would inherit that error silently.
    """
    fields = tuple(f for f in c7_fields if f.startswith("c7_"))
    if not fields:
        raise ValueError("no c7_ columns given: refusing to build a "
                         "session table with no snapshot")
    conn.executescript(schema(fields))
    conn.execute("INSERT OR IGNORE INTO session_counter (id, next_seq) "
                 "VALUES (1, 1)")
    conn.execute("INSERT OR IGNORE INTO segment_state "
                 "(id, segment_seq, games_at_boundary) VALUES (1, 1, NULL)")
    conn.execute("INSERT OR IGNORE INTO activity_state "
                 "(id, last_games_played, params_version) "
                 "VALUES (1, NULL, NULL)")
    conn.execute("INSERT OR IGNORE INTO record_counter (id, next_record) "
                 "VALUES (1, 1)")
    # A MIGRATION, because `activity_state` already exists on any gateway
    # that ran yesterday's build and CREATE TABLE IF NOT EXISTS will not
    # widen it. Same lesson as the `interrogations` migration: the gateway
    # that has been running longest is the one a missing column breaks.
    have = {row[1] for row in conn.execute(
        "PRAGMA table_info(activity_state)")}
    for column in ("card_number", "card_in_at"):
        if column not in have:
            conn.execute(f"ALTER TABLE activity_state ADD COLUMN "
                         f"{column} TEXT")
    for column in ("reserve_games_mark", "reserve_epoch", "card_epoch"):
        if column not in have:
            conn.execute(f"ALTER TABLE activity_state ADD COLUMN "
                         f"{column} INTEGER")
    # The same for `segment_state`'s extra boundary marks. A gateway that
    # ran yesterday's build has the table with games_at_boundary only.
    have = {row[1] for row in conn.execute(
        "PRAGMA table_info(segment_state)")}
    for column in ("coin_in_at_boundary", "coin_out_at_boundary",
                   "baseline_epoch"):
        if column not in have:
            conn.execute(f"ALTER TABLE segment_state ADD COLUMN "
                         f"{column} INTEGER")
    _migrate_record_numbers(conn)
    if rte_enabled:
        # Arm them, and only from NULL: a restart must not reset totals
        # that have been accumulating. The undrained state table is what
        # carries them across a restart (Fable's condition 4); events
        # missed while the poller was down are simply missing, and the
        # game count against the meter delta is what reports that.
        conn.execute(
            "UPDATE segment_state SET rte_total_games = COALESCE(rte_total_games, 0), "
            "rte_total_wager_cents = COALESCE(rte_total_wager_cents, 0), "
            "rte_total_win_credits = COALESCE(rte_total_win_credits, 0), "
            "rte_total_win_cents = COALESCE(rte_total_win_cents, 0), "
"rte_total_wins_unconverted = "
            "COALESCE(rte_total_wins_unconverted, 0), "
            "rte_total_overmax_games = COALESCE(rte_total_overmax_games, 0), "
            "rte_total_overmax_credits = "
            "COALESCE(rte_total_overmax_credits, 0), "
            "rte_total_overmax_cents = "
            "COALESCE(rte_total_overmax_cents, 0) "
            "WHERE id = 1")
    conn.commit()


# --- the snapshot, which never polls ----------------------------------------

@dataclasses.dataclass
class Snapshot:
    """The last C-7 values the poller read, and when it read them.

    `source` is SOURCE_UNAVAILABLE with `values` empty when the machine
    has not answered C-7 or any fallback yet. That row then carries 154
    NULLs and says so, rather than borrowing numbers from somewhere else.
    """
    values: dict
    source: str
    polled_at: str | None
    meters_id: int | None = None

    @property
    def known(self) -> bool:
        return self.source != SOURCE_UNAVAILABLE and bool(self.values)


def snapshot_from_current(conn: sqlite3.Connection,
                          source: str = SOURCE_C7) -> Snapshot:
    """Read `meters_current`. NO POLL -- this is a local SELECT.

    `meters_current` is one row rewritten in place by the poller's own
    cycle, so at --table-c7-interval 0 (every cycle, which is what both
    the lab and the floor units run) this is at most one cycle old. It
    holds still only while a drain is running, because C-7 is skipped
    then -- `swept = not state.draining` -- and that is the drain priority
    the operator wants untouched.
    """
    fields = snapshot_fields(conn)
    if not fields:
        raise RuntimeError("install_schema() has not run: no snapshot "
                           "columns are known")
    cols = ", ".join(fields)
    try:
        row = conn.execute(
            f"SELECT polled_at, {cols} FROM meters_current WHERE id = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        # No meters_current at all: a bench database, or a poller that has
        # never completed a cycle. Not an error, and not a guess either.
        return Snapshot({}, SOURCE_UNAVAILABLE, None)
    if row is None:
        return Snapshot({}, SOURCE_UNAVAILABLE, None)
    polled_at, values = row[0], dict(zip(fields, row[1:]))
    if all(v is None for v in values.values()):
        # The row exists but C-7 has never answered. Say unavailable
        # rather than write 154 NULLs under a source of "c7", which would
        # claim a reading that never happened.
        return Snapshot({}, SOURCE_UNAVAILABLE, polled_at)
    return Snapshot(values, source, polled_at)


def snapshot_from_values(values: dict, polled_at: str,
                         source: str = SOURCE_C7) -> Snapshot:
    """A snapshot from a reading the caller ALREADY HAS.

    This is the path the poller uses, and it exists for Fable's caution 2:
    "If a boundary reading goes to both meters_history and the session
    row, both must come from the SAME read, or they disagree by a spin and
    someone files it as a bug." Passing the one reading object to both
    writers makes that impossible rather than merely discouraged.
    """
    # The c7_ keys of the reading itself. The TABLE decides which of
    # them are actually written -- see _snapshot_binds -- so a values
    # dict wider or narrower than the table is harmless.
    taken = {f: v for f, v in values.items() if f.startswith("c7_")}
    if all(v is None for v in taken.values()):
        return Snapshot({}, SOURCE_UNAVAILABLE, polled_at)
    return Snapshot(taken, source, polled_at)


def _snapshot_binds(conn: sqlite3.Connection,
                    snap: Snapshot) -> tuple[list[str], list]:
    """The columns to write and their values.

    THE TABLE decides the column list, not the snapshot and not a
    global: an INSERT may only name columns that exist, and the snapshot
    supplies values by name for whichever of them it has. A reading
    wider or narrower than the table is then harmless in both
    directions.
    """
    cols = list(snapshot_fields(conn))
    return cols, [snap.values.get(c) for c in cols]


# --- writing rows ------------------------------------------------------------

def _card_present(kind: str, card_number: str | None) -> int:
    """Is a card in the reader AS OF THIS ROW? Derived from the kind, not
    from whether a card is named.

    THE ONE ROW WHERE THOSE DIFFER IS `card_out`, and it was wrong until
    2026-12-02: that row NAMES the card so the record says which card
    left, and `1 if card_number else 0` therefore made it say the card was
    still in. It is the field a reader would check to answer *"was a card
    in at the cashout?"*, which is the operator's own anti-trick question:

      *"Most people try to trick us by removing their cards before the
      cashout thinking that their winning won't reflect on their customer
      statistics."*

    Derived from the kind rather than passed in, so no caller can forget
    it: a `card_out` row observes a removal by definition.
    """
    if kind == "card_out":
        return 0
    return 1 if card_number else 0


def write_session_event(conn: sqlite3.Connection, *,
                        session_seq: int | None,
                        kind: str, occurred_at: str, snap: Snapshot,
                        segment_seq: int | None = None,
                        epoch_id: int | None = None,
                        credit: int | None = None,
                        card_number: str | None = None,
                        card_in_at: str | None = None,
                        card_out_at: str | None = None,
                        rule: str | None = None,
                        params_version: int | None = None,
                        spans_gap_seconds: float | None = None,
                        epochs_spanned: int | None = None,
                        now: str | None = None) -> int:
    """Insert ONE immutable session row. Returns its id.

    There is no update_session_event() in this module, and that is
    deliberate: see the module docstring. If a fact changes, it is another
    row.
    """
    if kind not in SESSION_KINDS:
        raise ValueError(f"not a session kind: {kind!r}")
    cols, binds = _snapshot_binds(conn, snap)
    # The RTE totals as they stand, copied in. Like the C-7 snapshot
    # beside them they are a LEVEL, so a reader subtracts two rows.
    totals = read_rte_totals(conn)
    fixed = ["session_seq", "segment_seq", "kind", "occurred_at",
             "recorded_at", "epoch_id", "meters_id", "meters_source",
             "meters_polled_at", "credit", "card_number", "card_present",
             "card_in_at", "card_out_at", "record_number", "rule",
             "params_version", "spans_gap_seconds", "epochs_spanned"]
    names = fixed + list(_RTE_TOTALS) + cols
    marks = ", ".join("?" for _ in names)
    cur = conn.execute(
        f"INSERT INTO play_session_events ({', '.join(names)}) "
        f"VALUES ({marks})",
        [session_seq, segment_seq, kind, occurred_at, now or utc_now(),
         epoch_id, snap.meters_id, snap.source, snap.polled_at, credit,
         card_number, _card_present(kind, card_number), card_in_at,
         card_out_at, _take_record(conn),
         rule, params_version, spans_gap_seconds, epochs_spanned]
        + [totals[n] for n in _RTE_TOTALS] + binds)
    return int(cur.lastrowid)


def write_money_event(conn: sqlite3.Connection, *, movement: str,
                      occurred_at: str, snap: Snapshot,
                      amount_cents: int | None = None,
                      epoch_id: int | None = None,
                      session_seq: int | None = None,
                      reference: str | None = None,
                      origin: str | None = None,
                      credit: int | None = None,
                      segment_seq: int | None = None,
                      now: str | None = None) -> int:
    """Insert ONE immutable ledger row. Returns its id.

    `segment_seq` is normally decided here, as a side effect of writing
    the row, so two rows for one movement cannot each advance it. The
    caller passes one ONLY when it has already advanced the segment for
    this same movement and something else has to share the number --
    `record_movement` does that for the session `open` row, which must
    not land in the previous customer's segment.
    """
    if movement not in MONEY_MOVEMENTS:
        raise ValueError(f"not a money movement: {movement!r}")
    if segment_seq is None:
        segment_seq = segment_for_money(conn, snap, now=now)
    totals = read_rte_totals(conn)
    cols, binds = _snapshot_binds(conn, snap)
    fixed = ["movement", "amount_cents", "occurred_at", "recorded_at",
             "epoch_id", "session_seq", "segment_seq", "record_number",
             "reference", "origin", "meters_id", "meters_source",
             "meters_polled_at", "credit"]
    names = fixed + list(_RTE_TOTALS) + cols
    marks = ", ".join("?" for _ in names)
    cur = conn.execute(
        f"INSERT INTO money_events ({', '.join(names)}) VALUES ({marks})",
        [movement, amount_cents, occurred_at, now or utc_now(), epoch_id,
         session_seq, segment_seq, _take_record(conn), reference, origin,
         snap.meters_id, snap.source, snap.polled_at, credit]
        + [totals[n] for n in _RTE_TOTALS] + binds)
    return int(cur.lastrowid)


# --- parameters --------------------------------------------------------------

@dataclasses.dataclass
class SessionParams:
    """The spec's seven open items, as far as the card-absent half needs.

    Defaults are placeholders until the server delivers a versioned set on
    PULL_INVITE (Fable's side). `version` is stamped onto every row the
    rules decide, so a session closed by Timer_Out stays auditable after
    Timer_Out is changed.
    """
    # S-02, Timer_Out: seconds of no play before a session closes when
    # the credit left on the machine is at or below Threshold_Out.
    timer_out_s: float = 300.0
    # S-02, Timer_Out_High: the longer wait when the credit left is ABOVE
    # Threshold_Out, because a player who left real money on a machine is
    # more likely to come back to it than one who left small change.
    timer_out_high_s: float = 900.0
    # Threshold_Out: the level that chooses between the two timers above.
    #
    # IN CENTS, NOT CREDITS, and the change was forced by his own number.
    # Operator, 2026-12-02: *"Our low threshold will be 49cents."* That is
    # MONEY. Held as credits it is not portable: 49 credits on a 25c
    # cabinet is 12.25 in that cabinet's currency, so almost every
    # abandoned machine would take the SHORT timer with real money sitting
    # on it -- a 25-fold error in the direction that splits a returning
    # customer's play. His standing instruction is that the system has to
    # be universal, and a money threshold is; a credit threshold is only
    # correct on a one-cent cabinet.
    #
    # The comparison needs the accounting denomination (LP 0x1F) to
    # convert the credit reading. `_timer_choice` says what it does
    # without it.
    threshold_out_cents: int = 49
    # S-12, the parked-machine backstop. Kept SEPARATE rather than folded
    # into the two above because the spec numbers them separately and
    # their intended precedence is not stated anywhere this side can
    # read. So the code takes whichever applicable timer is SHORTEST and
    # records which rule fired -- the precedence is configuration, not a
    # guess compiled in. Raised with the operator.
    parked_timer_s: float = 3600.0
    # THERE IS NO OPEN THRESHOLD, and its removal is deliberate.
    # `open_threshold_credits` lived here until 2026-12-02 and was read in
    # exactly one place: the open rule that caused the reopen loop. The
    # operator's rule has no credit term in it at all -- a session opens
    # on money in or on a game played -- so a threshold has nothing to
    # gate, and a parameter that nothing reads is a missing rule waiting
    # to be mistaken for an implemented one. That lesson is already paid
    # for in this file: `timer_out_s` sat unread while S-02's main case
    # was simply not implemented. Flagged to the operator rather than
    # dropped silently, in case the spec means it to gate something else.
    version: int = 0


# --- the working row ---------------------------------------------------------

@dataclasses.dataclass
class Live:
    """The open session, as held in `session_state`. Never drained."""
    session_seq: int | None = None
    opened_at: str | None = None
    open_event_id: int | None = None
    card_number: str | None = None
    card_in_at: str | None = None
    last_credit: int | None = None
    last_activity_mono: float | None = None
    zero_credit_since_mono: float | None = None
    opened_mono: float | None = None
    gap_seconds: float = 0.0
    epochs_seen: str | None = None
    params_version: int | None = None

    @property
    def open(self) -> bool:
        return self.session_seq is not None


_LIVE_COLUMNS = ("session_seq", "opened_at", "open_event_id", "card_number",
                 "card_in_at", "last_credit", "last_activity_mono",
                 "zero_credit_since_mono", "opened_mono", "gap_seconds",
                 "epochs_seen", "params_version")


def read_live(conn: sqlite3.Connection) -> Live:
    row = conn.execute(
        f"SELECT {', '.join(_LIVE_COLUMNS)} FROM session_state WHERE id = 1"
    ).fetchone()
    if row is None:
        return Live()
    data = dict(zip(_LIVE_COLUMNS, row))
    data["gap_seconds"] = data["gap_seconds"] or 0.0
    return Live(**data)


def write_live(conn: sqlite3.Connection, live: Live,
               now: str | None = None) -> None:
    values = [getattr(live, c) for c in _LIVE_COLUMNS]
    conn.execute(
        f"INSERT OR REPLACE INTO session_state "
        f"(id, {', '.join(_LIVE_COLUMNS)}, updated_at) "
        f"VALUES (1, {', '.join('?' for _ in _LIVE_COLUMNS)}, ?)",
        values + [now or utc_now()])


def _take_seq(conn: sqlite3.Connection) -> int:
    """The next session number, assignable with NO SERVER.

    Operator: "Offline gateway should still start/stop session. So;
    gateway assigns and closes." (db_instance_id, session_seq) is then
    globally unique, because db_instance_id is generated once per database
    FILE (gateway/db.py:367) and changes exactly when row ids -- and this
    counter with them -- restart from 1.
    """
    row = conn.execute(
        "SELECT next_seq FROM session_counter WHERE id = 1").fetchone()
    seq = int(row[0]) if row else 1
    conn.execute("INSERT OR REPLACE INTO session_counter (id, next_seq) "
                 "VALUES (1, ?)", (seq + 1,))
    return seq


def _take_record(conn: sqlite3.Connection) -> int:
    """The next record number, shared by both drained tables.

    Taken inside whatever transaction the caller is in, so a rollback
    takes the number with it -- a duplicate ledger row rejected by the
    UNIQUE index leaves no number spent. Gaps would be harmless for
    ordering, but not spending one keeps the sequence meaning exactly
    "rows this gateway wrote".
    """
    row = conn.execute(
        "SELECT next_record FROM record_counter WHERE id = 1").fetchone()
    number = int(row[0]) if row else 1
    conn.execute("INSERT OR REPLACE INTO record_counter (id, next_record) "
                 "VALUES (1, ?)", (number + 1,))
    return number


# --- the rules ---------------------------------------------------------------

def open_session(conn: sqlite3.Connection, *, snap: Snapshot,
                 occurred_at: str, credit: int | None,
                 params: SessionParams, rule: str,
                 epoch_id: int | None = None,
                 card_number: str | None = None,
                 card_in_at: str | None = None,
                 segment_seq: int | None = None,
                 mono: float | None = None,
                 now: str | None = None) -> Live:
    """Open a session and write its `open` row. Returns the live state."""
    live = read_live(conn)
    if live.open:
        return live
    mono = time.monotonic() if mono is None else mono
    seq = _take_seq(conn)
    # The card went in when it went in. `card_in_at` is passed when the
    # caller knows that moment -- a money-in open reads it from the
    # standing card, because the customer reinserted the card BEFORE
    # putting money in and dating it "now" would misstate the fact the
    # leftover-claim rule is decided on.
    went_in = (card_in_at or occurred_at) if card_number else None
    event_id = write_session_event(
        conn, session_seq=seq, kind="open", occurred_at=occurred_at,
        snap=snap,
        # The segment this session's opening movement created, when the
        # caller knows it.
        #
        # THE PARAMETER IS NOT WHAT FIXED THE BUG, and saying so here
        # stops the next reader trusting it. Fable's reader assumed the
        # open row shares the money row's segment ("the open shares it; no
        # change there", 18:00 on 2026-12-02) and it did not: a new
        # customer's open row sat in the PREVIOUS customer's segment
        # whenever play had happened in between. **What fixed it was the
        # ORDERING** -- `record_movement` now advances the segment before
        # opening, so even `read_segment` below would return the right
        # number. Three mutants of this parameter all passed, which is how
        # that was discovered; the property the ordering rests on is
        # `segment_for_money` being idempotent for one snapshot, and
        # THAT has a test.
        segment_seq=(read_segment(conn)[0] if segment_seq is None
                     else segment_seq),
        epoch_id=epoch_id,
        credit=credit, card_number=card_number,
        card_in_at=went_in, rule=rule,
        params_version=params.version, now=now)
    live = Live(session_seq=seq, opened_at=occurred_at,
                open_event_id=event_id, card_number=card_number,
                card_in_at=went_in,
                last_credit=credit, last_activity_mono=mono,
                zero_credit_since_mono=None, opened_mono=mono,
                gap_seconds=0.0,
                epochs_seen=str(epoch_id) if epoch_id is not None else None,
                params_version=params.version)
    write_live(conn, live, now=now)
    return live


def close_session(conn: sqlite3.Connection, *, snap: Snapshot,
                  occurred_at: str, credit: int | None,
                  rule: str, epoch_id: int | None = None,
                  now: str | None = None) -> int | None:
    """Write the `close` row and clear the working state.

    The close row carries the closing snapshot AND the frozen
    `spans_gap_seconds` / `epochs_spanned`, read off the working table
    here and never back-patched afterwards. That freezing is what makes
    "no row is ever updated" possible at all.
    """
    live = read_live(conn)
    if not live.open:
        return None
    epochs = [e for e in (live.epochs_seen or "").split(",") if e]
    event_id = write_session_event(
        conn, session_seq=live.session_seq, kind="close",
        occurred_at=occurred_at, snap=snap,
        segment_seq=read_segment(conn)[0], epoch_id=epoch_id,
        credit=credit, card_number=live.card_number,
        card_in_at=live.card_in_at, rule=rule,
        params_version=live.params_version,
        spans_gap_seconds=live.gap_seconds,
        epochs_spanned=len(epochs) or None, now=now)
    write_live(conn, Live(), now=now)
    return event_id


def note_card(conn: sqlite3.Connection, *, snap: Snapshot, occurred_at: str,
              card_number: str | None, inserted: bool,
              params: SessionParams, epoch_id: int | None = None,
              credit: int | None = None,
              now: str | None = None) -> int | None:
    """A card went in or came out: its own immutable row.

    Card presence is NOT a column on an immutable row -- it would become a
    lie the moment the card came out -- and not a column on a drained row
    either, because that row can never be updated. It is a pair of rows,
    and the CURRENT state lives in `session_state`, which never leaves the
    gateway. This is also the only form that survives a card going out and
    coming back inside one session.
    """
    live = read_live(conn)
    # PHYSICAL PRESENCE FIRST, and outside the session question entirely.
    # The card is in the reader or it is not; sessions open and close
    # underneath that fact.
    write_standing_card(conn, card_number=card_number if inserted else None,
                        card_in_at=occurred_at if inserted else None,
                        now=now)
    if not live.open:
        # A CARD NEVER STARTS A SESSION -- answered by the operator,
        # 2026-12-02, and this is his sequence verbatim:
        #
        #   *"customer removes their card leave the machine below low
        #   threshold, that customer might come back and reinsert their
        #   card. This action will not trigger a session yet, only if
        #   card is in and there's money in and card is same as the
        #   previous session, then the leftover credits are claimed."*
        #
        # So: no row and no session here. What the reinsertion DOES is
        # recorded above, and `record_movement` stamps that card onto the
        # session the money then opens -- which is the whole mechanism
        # the carve-out needs, because the card goes in BEFORE the money.
        return None
    event_id = write_session_event(
        conn, session_seq=live.session_seq,
        kind="card_in" if inserted else "card_out",
        occurred_at=occurred_at, snap=snap,
        # BOTH DIRECTIONS ARE BOUNDARIES. Operator, 2026-12-03, via
        # Fable: *"Both in and out should start new segment. Do you think
        # otherwise?"* -- after this side had argued that a card OUT
        # should not be one.
        #
        # His decision, and Fable's reason for it, are better than the
        # argument they replaced. Mine was that the owner does not change
        # when the plastic leaves, so a boundary there would make it
        # easier to separate the post-removal play from its owner. That
        # confused the BOUNDARY with the ATTRIBUTION: the server decides
        # ownership from the card rows and his parameters, and the
        # boundary only gives it somewhere to cut. Without one it has
        # nothing to cut at -- and Fable's point is the sharp one: **a
        # card coming out is the best marker there will ever be for the
        # leftover-credit case.** The customer pulls the card and walks,
        # the next person plays the credit without adding money, no money
        # movement happens, so nothing else marks that handover at all.
        #
        # Same play test as money, in both directions: a bounce (S-11,
        # out and straight back in) must not mint two empty segments, and
        # a card inserted right after the bill must not mint one.
        segment_seq=advance_segment(conn, snap, now=now),
        epoch_id=epoch_id,
        credit=credit, card_number=card_number or live.card_number,
        card_in_at=occurred_at if inserted else live.card_in_at,
        # The ONLY row that can carry a removal time: an earlier row
        # cannot know a future removal, and a drained row can never be
        # updated to add one.
        card_out_at=None if inserted else occurred_at,
        rule="S-04" if inserted else "S-05",
        params_version=live.params_version, now=now)
    live.card_number = card_number if inserted else None
    live.card_in_at = occurred_at if inserted else None
    write_live(conn, live, now=now)
    return event_id


def note_split(conn: sqlite3.Connection, *, snap: Snapshot, occurred_at: str,
               credit: int | None, epoch_id: int | None = None,
               now: str | None = None) -> int | None:
    """S-09, a gaming-day cutover while a session is open.

    The gateway writes this ONLY when told: the gaming day is a CMS
    concept the cashdesk rolls at any hour -- "it can be 4am local time
    next day" -- so a gateway cannot know it and must not guess it. The
    server stamps the day; a gateway that was offline across a rollover
    writes nothing and keeps one unsplit session, which is a decided
    asymmetry rather than a defect.

    The TRIGGER is Fable's `gaming-day close` push and does not exist
    yet. This is the writer it will call.
    """
    live = read_live(conn)
    if not live.open:
        return None
    return write_session_event(
        conn, session_seq=live.session_seq, kind="split",
        occurred_at=occurred_at, snap=snap,
        # ALWAYS A BOUNDARY, play or no play -- `force=True`. Operator,
        # 2026-12-02: *"New segment for new gaming date is for floors that
        # are operating 24 hours and for us to calculate the daily
        # win/loss of the customer. New gaming date ends previous day's
        # win/loss and starts win/loss from zero."* A day's play must
        # never sit in a segment that opened on the previous day, and
        # that holds whether or not anybody had played when the date
        # rolled -- so this one does not take the play test.
        segment_seq=advance_segment(conn, snap, force=True, now=now),
        epoch_id=epoch_id,
        credit=credit, card_number=live.card_number, rule="S-09",
        params_version=live.params_version,
        spans_gap_seconds=live.gap_seconds, now=now)


def _timer_choice(conn: sqlite3.Connection, credit: int,
                  params: SessionParams) -> tuple[bool, str]:
    """Is this the Timer_Out_High case? And say WHY, for the close row.

    Threshold_Out is money (*"Our low threshold will be 49cents"*) and the
    credit reading is accounting credits, so the comparison needs LP
    0x1F's denomination to convert.

    **WITHOUT THE DENOMINATION IT TAKES THE HIGH TIMER**, which is a
    decision and not a default. The two errors are not symmetrical:
    closing EARLY on a machine that still holds real money splits a
    returning customer's play across two sessions, which is the
    misattribution the spec exists to prevent; closing LATE only delays a
    close that both timers reach anyway, since Timer_Out_High is a longer
    wait and not a refusal. So an unmeasurable credit level is treated as
    "might be real money", never as small change.
    """
    denom = accounting_denomination(conn)
    if denom is None:
        return True, ("no accounting denomination: credit level could not "
                      "be valued, so the LONG timer was used")
    cents = credit * denom
    if cents > params.threshold_out_cents:
        return True, (f"{credit} credits at {denom}c = {cents}c, above "
                      f"Threshold_Out {params.threshold_out_cents}c")
    return False, (f"{credit} credits at {denom}c = {cents}c, at or below "
                   f"Threshold_Out {params.threshold_out_cents}c")


def evaluate(conn: sqlite3.Connection, *, snap: Snapshot, credit: int | None,
             params: SessionParams, occurred_at: str,
             epoch_id: int | None = None, mono: float | None = None,
             identity_changed: bool = False,
             gap_seconds: float = 0.0,
             out_of_service: bool = False,
             now: str | None = None) -> list[str]:
    """One cycle's worth of session rules. Returns what it did, for logging.

    Called from the poller's cycle with the reading it ALREADY has. Polls
    nothing. Writes at most one session row per call.

    The card-absent rules, all implementable with no reader because S-17
    says so -- "'Unknown' is a real session from its first credit,
    governed by the same card-absent rules... as any carded session with
    the card out":

      S-16  MONEY IN ONLY, and from `record_movement`, not here. Never
            on standing credit and never on a game played
      S-01  credit reaches zero -> close
      S-02  Timer_Out / Timer_Out_High, chosen by Threshold_Out
      S-12  parked machine: credit sitting unplayed -> close anyway
      A3    the machine identity changed -> close

    RESERVE PAUSES ALL THREE IDLE TIMERS. Operator, 2026-12-02, confirmed
    directly: *"Yes, all three idle timers should pause during reserve"* --
    Timer_Out, Timer_Out_High and the parked-machine backstop. While the
    cabinet is out of service by the attendant (`out_of_service`), idle
    time does not accumulate, and when the reserve ends it counts from
    that moment. There is no cap: *"No, reserve doesn't end without anyone
    going through the attendant menu"*, and a reserve may run to the next
    day. A reserve left standing too long is the SERVER's reminder to
    raise, from the reserve_on row, not a close here.

    A comms restore does NOT close a session (S-10): a session is never
    closed solely because live data stopped arriving. That is why
    `identity_changed` is passed in separately from any notion of a gap --
    on 2026-11-30 cable moves alone opened two epochs, and if a session
    closed on every one of those a customer's wager would be split and
    misattributed, which is the exact failure the spec exists to prevent.
    """
    mono = time.monotonic() if mono is None else mono
    live = read_live(conn)
    did: list[str] = []

    # THE ACTIVITY BASELINE. Taken before any rule runs and recorded on
    # EVERY cycle, including the ones that return early below -- a
    # baseline that skipped a cycle would read the skipped movement as new
    # on the following one, which is the reopen loop wearing another hat.
    #
    # STRICTLY GREATER, so a meter that went DOWN (a RAM clear) is not
    # movement; it just becomes the new baseline. NULL baseline is not
    # movement either: a gateway starting up beside a machine mid-play
    # sees that number for the first time and must not invent a session
    # out of it.
    games_before, _ = read_activity(conn)
    raw_games = snap.values.get(GAMES_PLAYED_COLUMN)
    games_now = None if raw_games is None else int(raw_games)
    games_moved = (games_before is not None and games_now is not None
                   and games_now > games_before)
    # An unavailable snapshot keeps the OLD baseline rather than blanking
    # it, so the games played while C-7 was unanswerable are still caught
    # by the first reading that comes back.
    write_activity(conn, games=games_before if games_now is None else games_now,
                   params_version=params.version, now=now)

    # Gap seconds accumulate on the working row whether or not anything
    # else happens, so the close row can freeze a true total.
    if live.open and gap_seconds:
        live.gap_seconds = (live.gap_seconds or 0.0) + gap_seconds
        write_live(conn, live, now=now)

    # A3 FIRST. A machine identity change means the rows after it belong
    # to a different cabinet, so the session must end before anything else
    # is decided about it.
    if live.open and identity_changed:
        close_session(conn, snap=snap, occurred_at=occurred_at,
                      credit=credit, rule="A3-identity-change",
                      epoch_id=epoch_id, now=now)
        return ["closed: the machine identity changed"]

    if live.open and epoch_id is not None:
        seen = [e for e in (live.epochs_seen or "").split(",") if e]
        if str(epoch_id) not in seen:
            live.epochs_seen = ",".join(seen + [str(epoch_id)])
            write_live(conn, live, now=now)

    if credit is None:
        # No credit reading this cycle. Not a reason to close anything:
        # S-10 again. The timers run on monotonic time and will fire on a
        # later cycle if the machine really is idle.
        #
        # AND IT IS DELIBERATELY BEFORE THE OPEN RULE. Every rule that
        # CLOSES a session reads the balance -- S-01 at zero, and S-02's
        # choice between Timer_Out and Timer_Out_High by Threshold_Out --
        # so a session opened with no source for it could never be closed.
        # An unbounded open session is a record that is wrong rather than
        # absent, and his rule on that is settled: *"i prefer false
        # refusal than falsely accepting an outcome unknown"*.
        #
        # WHAT CHANGED ON 2026-12-02: this used to mean "no
        # `--credit-poll-every`, no sessions", which was the wrong
        # conclusion from a true premise -- the LP 0x1A sampler was never
        # the only source. `credit_now` takes C-7's own gauge from the
        # snapshot the cycle already holds, so None here now means only
        # that NEITHER source has answered yet: no sample and no completed
        # C-7 sweep.
        return did

    if not live.open:
        # NOTHING HERE OPENS A SESSION, and that is the rule rather than
        # an omission. Operator, 2026-12-02, after a first version of
        # this fix opened one on a game being played as well:
        #
        #   *"Session opening rules must be very clear; leftover credit
        #   after session closed shouldn't start a new session. MONEY IN
        #   IS THE ONLY WAY THAT SESSION STARTS. Left over credits from a
        #   closed session will stay at no man's land unless next session
        #   has the same card in as the previous session's owner."*
        #
        # So the only open is in `record_movement`, where the gateway
        # learns money arrived. A game played on LEFTOVER credit opens
        # nothing: there is no identified customer, and a session number
        # would imply one. That is the stricter reading and it is his --
        # it refuses to invent a customer, which is the whole point of
        # the two problems this gateway exists to fix.
        #
        # Games played still matter here: below, as ACTIVITY for the idle
        # timers of a session that is already open. Opening is not among
        # their jobs.
        return did

    # RESERVE: idle time does not accumulate. Implemented by moving the
    # activity mark forward rather than by skipping the timer checks, so
    # that when the reserve ends the clock starts from THAT MOMENT --
    # point 3 of the decided rule -- instead of resuming a count that had
    # been running all along. Done before the timers are considered, and
    # it holds all three at once because they all measure from this mark.
    if out_of_service and not _reserve_is_over(conn, games_now):
        live.last_activity_mono = mono
        write_live(conn, live, now=now)
        return did + ["idle timers held: the cabinet is out of service by "
                      "the attendant"]
    if out_of_service:
        # THE HOLD ENDS ONLY ON PLAY THAT POSTDATES THE RESERVE, and the
        # mark is what makes that safe.
        #
        # HIS RULING FIRST, because it governs: *"a session open when a
        # cabinet is reserved never closes by any timer. It can be
        # reserved for days if necessary."* So nothing here may shorten a
        # reserve, and a reserve of days is correct.
        #
        # WHAT IS NOT COVERED BY THAT. The poller's
        # `state.attendant_out_of_service` is STICKY FOR THE RUN by
        # design: `send_startup` re-enables a machine disabled "by any
        # other means", so a gateway that cleared it on a timer would put
        # a locked-out cabinet back on the floor against the attendant,
        # and SAS gives no "back in service" event. Correct for that
        # purpose. But it means that once a cabinet has EVER been
        # reserved in a run, the hold moves the activity mark forward on
        # every later cycle -- so after the attendant clears the reserve
        # and a customer plays and leaves, no idle timer can ever fire
        # again and only S-01 at zero credit can close the session.
        #
        # A CABINET OUT OF SERVICE CANNOT BE PLAYED, so a game played
        # after the reserve began is positive evidence it has ended. It
        # is measured against the games count AT THE RESERVE'S START, not
        # against the previous cycle: a first version compared cycles, and
        # a games jump arriving in the SAME cycle as the reserve would
        # have ended the hold at the very start of a genuine reserve --
        # against his ruling, at the worst moment.
        #
        # IT WRITES NO ROW. His other ruling: *"A reserve left standing
        # too long is the SERVER's reminder to raise, from the reserve_on
        # row, not a close here."* The gateway never sees the attendant
        # clear it, so it does not claim to.
        # THE MARK IS NOT CLEARED HERE, and a first version did clear it.
        # `_reserve_is_over` answers False for a mark of NULL -- which has
        # to mean "no reserve start was recorded, so hold", the
        # conservative reading of his *"days if necessary"*. Clearing the
        # mark therefore made the NEXT cycle hold all over again, with the
        # sticky flag still set: the resume lasted exactly one cycle.
        # Leaving it, the count stays above it and the reserve stays over
        # until a new one re-marks it.
        did.append("idle timers resumed: a game was played AFTER the "
                   "reserve began, so the cabinet is back in service "
                   "whatever the sticky out-of-service flag still says")

    # Activity for the idle timers. The games-played meter moving is the
    # operator's own measure of play, and it catches what a credit
    # comparison misses: a spin whose win returns the credit to the same
    # number between two cycles is a played game, not an idle machine.
    played = (games_moved
              or (live.last_credit is not None and credit != live.last_credit))
    if played:
        live.last_activity_mono = mono

    if credit <= 0:
        # S-01. Credit reaching zero closes the session at once -- there
        # is nothing left to play with and nothing to attribute.
        #
        # UNLESS RESTRICTED CREDIT IS STILL ON THE MACHINE, and this guard
        # exists because the operator described the real flow (2026-12-02):
        #
        #   *"when a customer plays with restricted credit, wager is
        #   consumed from restricted credit but the amount won are
        #   cashable. So when a customer has both cashable and restricted
        #   credits and presses the cashout, the first ticket that comes
        #   out is a cashable ticket. Customer can continue playing with
        #   the rest of the restricted credits or may want to cash that out
        #   by pressing cashout button again."*
        #
        # So a cashout can leave a PLAYING customer behind. Whether the
        # gauge already reflects that depends on an unverified fact: LP
        # 0x1A reads MeterCode 0x0C, which Table C-7 calls "current
        # credits" against 0x1B's "current restricted credits" -- read
        # here and everywhere else as a TOTAL and its PORTION, but never
        # MEASURED, because all five stored captures were taken on idle
        # cabinets with both meters at zero (LAB-PENDING 45).
        #
        # This guard makes the rule correct WITHOUT that fact. If the gauge
        # is a total, restricted credit already keeps it above zero and
        # this is a no-op. If the gauge is cashable-only, this is what
        # stops S-01 closing a session under a customer who is still
        # playing -- splitting one customer across two sessions, which is
        # the misattribution he objects to. Positive evidence only: an
        # unknown restricted meter closes as before, because an unreadable
        # meter must not hold a session open for ever.
        #
        # AND IT COSTS NO POLL. His own instruction: *"the calculation can
        # be made with the information that is already in c7 table"* --
        # this is the snapshot the cycle already holds.
        restricted = snap.values.get(RESTRICTED_CREDITS_COLUMN)
        if restricted is not None and int(restricted) > 0:
            live.last_credit = credit
            write_live(conn, live, now=now)
            return did + [f"S-01 held: the cashable balance is zero but "
                          f"{int(restricted)} restricted credits are still "
                          f"on the machine, so the customer can still play"]
        close_session(conn, snap=snap, occurred_at=occurred_at, credit=credit,
                      rule="S-01", epoch_id=epoch_id, now=now)
        return did + ["closed: credit reached zero (S-01)"]

    # Credit is still on the machine, so S-01 does not apply and a timer
    # decides. Threshold_Out chooses WHICH Timer_Out; S-12's parked
    # backstop is considered alongside it rather than ranked against it,
    # and the shortest one that has expired is the one that fires. That
    # keeps the precedence in the operator's parameters instead of in an
    # assumption here.
    # NOT `a or b or mono`: a monotonic reading of 0.0 is legitimate and
    # FALSY, so an `or` chain silently substituted `mono` and made every
    # idle time zero -- the timers could never fire. Caught by
    # test_threshold_out_picks_the_short_timer_for_small_change, which is
    # the whole reason to test a timer at its boundary rather than trust
    # it. Explicit None checks only.
    since = live.last_activity_mono
    if since is None:
        since = live.opened_mono
    if since is None:
        since = mono
    idle = mono - since
    high, why = _timer_choice(conn, credit, params)
    candidates = [
        (params.timer_out_high_s if high else params.timer_out_s,
         "S-02-high" if high else "S-02",
         "Timer_Out_High" if high else "Timer_Out"),
        (params.parked_timer_s, "S-12", "the parked-machine timer"),
    ]
    expired = [(limit, rule, label) for limit, rule, label in candidates
               if limit > 0 and idle >= limit]
    if expired:
        limit, rule, label = min(expired)
        close_session(conn, snap=snap, occurred_at=occurred_at, credit=credit,
                      rule=rule, epoch_id=epoch_id, now=now)
        return did + [f"closed: {label} at {limit:.0f}s, {idle:.0f}s idle "
                      f"with {credit} credits on it ({rule}; {why})"]

    live.last_credit = credit
    write_live(conn, live, now=now)
    return did


# --- the poller's whole integration surface ---------------------------------

def latest_credit(conn: sqlite3.Connection) -> int | None:
    """The newest LP 0x1A credit reading, or None. A local SELECT.

    The gauge is written by the poller's credit sampler, which fires only
    in the one moment a poll provably cannot displace an event -- right
    after a heartbeat drained the queue to empty. Reading it back here
    costs nothing and adds no poll, which is the whole point: the
    operator's constraint on the sampler was *"All our aim is gathering
    correct data without jeopardizing the correct polling"*, and a session
    must not weaken it.

    Returns None when `--credit-poll-every` is off or no sample has landed
    yet. None is a real answer and `evaluate` treats it as "no reading
    this cycle", never as zero credit -- which would close every session
    on a gateway with the sampler disabled.

    AND NONE WHEN THE ONLY SAMPLES ARE ANOTHER CABINET'S. A gateway keeps
    its database across a swap, so the newest row in this table can be
    the balance of the machine that was just wheeled out -- MEASURED
    2026-12-03: 247 pulled with 38,000 credits on the clock, 244 wheeled
    in reporting 0, and this answered 38,000. `credit_now` then falls
    through to C-7's own gauge, which is this cycle's reading of the
    cabinet actually in front of it, so the fix costs nothing but the
    freshness the sampler was buying, and only until it fires again.

    A row whose epoch is NULL is still accepted: that is a database from
    before the column, not evidence of a swap.

    THE NEWEST ROW, AND THEN JUDGED -- never a filter that reaches PAST
    a refused row to an older one. An older row is older AND of unknown
    provenance, so skipping back to it would answer with something worse
    than the row just rejected.
    """
    try:
        row = conn.execute(
            "SELECT credits, epoch_id FROM credit_samples "
            "ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        # NO SUCH COLUMN is not the same as no sample, and conflating them
        # would silently disable the sampler on any gateway the poller's
        # migration has not reached yet -- which is worse than the bug
        # this guard is for. Fall back to the old query: an unmigrated
        # table has no epochs to compare, which is an ABSENCE, and this
        # module refuses only on a KNOWN change.
        try:
            row = conn.execute(
                "SELECT credits, NULL FROM credit_samples "
                "ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            return None            # no credit_samples table at all
    if row is None or row[0] is None:
        return None
    live = current_epoch(conn)
    if row[1] is not None and live is not None and int(row[1]) != live:
        return None
    return int(row[0])


def credit_now(conn: sqlite3.Connection, snap: Snapshot) -> int | None:
    """The credit balance, from the LP 0x1A sampler or else from C-7.

    TWO SOURCES FOR ONE QUANTITY, and C-7 is the one that is always there.
    MeterCode 0x0C is the same gauge LP 0x1A returns, and the poller has
    cross-checked the pair every cycle since 2026-11-13. So:

      * the SAMPLER first, where `--credit-poll-every` is on, because it
        fires in the one moment a poll provably cannot displace an event
        and is therefore the fresher of the two;
      * otherwise C-7, from the snapshot this cycle ALREADY HOLDS. No
        poll, no second request, nothing added to the wire.

    **This is why sessions no longer require `--credit-poll-every`.** They
    used to refuse to open without it, on the ground that every closing
    rule reads the gauge -- which was true, and the wrong conclusion: the
    gauge was never the only source. His rule, 2026-12-02: *"All others
    can be removed from polling but c7 is carrying everything we need."*

    None only when neither source has a reading -- no sample yet AND no
    C-7 value, which means the C-7 sweep has not completed once. Then the
    rules still refuse, because a session nothing can close is worse than
    no session.
    """
    sampled = latest_credit(conn)
    if sampled is not None:
        return sampled
    value = snap.values.get(CURRENT_CREDITS_COLUMN)
    return None if value is None else int(value)


# A gaming-day close that reaches the poller this long after the client
# received it is not acted on. The split row's whole value is that it
# marks the MOMENT the day changed; a poller that was stopped for ten
# minutes would mark the wrong one, and the server divides the segment
# from its own meter readings instead (Annex A, S-51).
INBOX_STALE_S = 60.0


def take_inbox(conn: sqlite3.Connection, *, snap: Snapshot,
               credit: int | None, epoch_id: int | None,
               now: str) -> list[str]:
    """Act on what the server has said about sessions since last cycle.

    This is the trigger `note_split` was waiting for (2026-12-03). The
    client (which owns the socket) leaves a row in
    `session_inbox`; this is the only place that reads it. One kind so
    far: `gaming_day_close`. Polls nothing and reaches no network: it is
    two local statements and a call to the writer above.
    """
    try:
        waiting = conn.execute(
            "SELECT id, kind, reference, received_at, late FROM "
            "session_inbox WHERE handled_at IS NULL ORDER BY id").fetchall()
    except sqlite3.OperationalError:
        return []                  # no link client has ever run here
    did = []
    for row_id, kind, reference, received_at, told_late in waiting:
        if kind != "gaming_day_close":
            outcome = f"ignored: unknown kind {kind!r}"
        elif told_late:
            # The server says this gateway was told after the fact. The
            # close is on record here with the server's own time; nothing
            # is marked and nothing is corrected. The server is the
            # authority and divides the sessions itself.
            outcome = "recorded only: the server told this gateway late"
        else:
            try:
                late = (datetime.datetime.fromisoformat(now)
                        - datetime.datetime.fromisoformat(received_at)
                        ).total_seconds()
            except (TypeError, ValueError):
                late = None
            if late is None or late > INBOX_STALE_S or late < -INBOX_STALE_S:
                outcome = (f"not acted on: reached the poller "
                           f"{'at an unreadable time' if late is None else f'{late:.0f} s after it arrived'}"
                           "; the server divides the segment itself")
            else:
                event_id = note_split(conn, snap=snap, occurred_at=now,
                                      credit=credit, epoch_id=epoch_id,
                                      now=now)
                outcome = ("no session open, nothing to mark"
                           if event_id is None else
                           f"split row {event_id}: a new segment starts")
        conn.execute("UPDATE session_inbox SET handled_at = ?, outcome = ? "
                     "WHERE id = ?", (now, outcome, row_id))
        did.append(f"gaming day {reference} closed: {outcome}")
    return did


# The parameters a server may set, and the type each must arrive as. A
# name that is not here is ignored, so a newer server cannot make an
# older poller misbehave.
SERVER_PARAMS = {"timer_out_s": float, "timer_out_high_s": float,
                 "threshold_out_cents": int, "parked_timer_s": float,
                 "version": int}


def params_in_force(conn: sqlite3.Connection,
                    fallback: SessionParams) -> SessionParams:
    """The server's parameters if it has sent any, otherwise `fallback`.

    The client writes what the server sends into `session_params`; this
    reads it, once a cycle, with one local SELECT. A value of the wrong
    type, or below zero, is dropped and the fallback's kept for that one
    name: a parameter set must never be able to stop sessions closing.
    """
    try:
        row = conn.execute(
            "SELECT params_json FROM session_params WHERE id = 1").fetchone()
    except sqlite3.OperationalError:
        return fallback
    if row is None:
        return fallback
    try:
        sent = json.loads(row[0])
    except (TypeError, ValueError):
        return fallback
    if not isinstance(sent, dict):
        return fallback
    changed = {}
    for name, kind in SERVER_PARAMS.items():
        value = sent.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value < 0:
            continue
        changed[name] = kind(value)
    return dataclasses.replace(fallback, **changed) if changed else fallback


def on_cycle(conn: sqlite3.Connection, *, values: dict, now: str,
             params: SessionParams, epoch_id: int | None = None,
             identity_changed: bool = False,
             gap_seconds: float = 0.0,
             out_of_service: bool = False,
             credit: int | None = None,
             mono: float | None = None) -> list[str]:
    """Everything the poller has to call. ONE function, by design.

    `values` is the reading the poller already holds for its own
    `meters_current` write, passed in rather than re-read -- Fable's
    caution 2, made structural: the session row and the meter row cannot
    disagree by a spin because there is only one reading.

    Never raises. A session is bookkeeping; a poller that died on a floor
    at 3am is not recoverable, and the same rule already governs epoch
    bookkeeping at the call site this sits beside.
    """
    try:
        params = params_in_force(conn, params)
        snap = snapshot_from_values(values, now)
        if credit is None:
            credit = credit_now(conn, snap)
        # The over-max limit is refreshed from THIS cycle's reading,
        # because the selected game is a meter and can change between
        # games. Done here rather than in note_rte_event, which sees only
        # an event's own fields.
        refresh_max_bet(conn, values, now=now)
        # THE NET UNDER THE EVENT PATHS. Only when the comparison is
        # meaningful: without the accounting denomination every movement
        # would read as unledgered and this would manufacture a
        # meter_delta row for every real event.
        reconciled = (reconcile_to_meters(conn, values, now=now)
                      if reconcile_ready(conn) else [])
        # Before the rules run: a day that closed while this session is
        # open must be marked on THIS reading, not on one the timers have
        # already acted on.
        told = take_inbox(conn, snap=snap, credit=credit, epoch_id=epoch_id,
                          now=now)
        did = evaluate(conn, snap=snap, credit=credit, params=params,
                       occurred_at=now, epoch_id=epoch_id, mono=mono,
                       identity_changed=identity_changed,
                       gap_seconds=gap_seconds,
                       out_of_service=out_of_service, now=now)
        warning = overmax_warning(conn)
        return reconciled + told + did + ([warning] if warning else [])
    except Exception as exc:                                    # noqa: BLE001
        return [f"WARNING: session bookkeeping failed "
                f"({type(exc).__name__}: {exc}); the poll loop continues "
                f"and no session row was written this cycle"]


# --- segments ----------------------------------------------------------------

# The C-7 meter that decides a segment boundary. Named once, here, because
# the rule is "this meter moved" and nothing else: a credit change also
# happens on a cashout, and an RTE-derived count cannot be the yardstick
# that RTE is later checked against.
GAMES_PLAYED_COLUMN = "c7_games_played"

# EVERY C-7 METER THAT EVIDENCES PLAY, not just the games counter.
# Operator, 2026-12-02, on the boundary test: *"segment boundary asking
# 'has a game been played since the last money movement?' Also should
# check c7 meters delta."*
#
# He is right, and the games counter alone has a hole: `total coin in`
# moves when the WAGER IS TAKEN and `games played` only when the game
# COMPLETES. A game interrupted between those two -- a power loss, a
# tilt, a reset mid-game -- took the customer's money and never
# incremented the counter. The money moved, so play happened, so the next
# money movement belongs in a new segment. Reading only the counter
# merged it into the previous one.
#
# Each entry here moves ONLY on play, which is the whole requirement:
PLAY_METERS: tuple[str, ...] = (
    GAMES_PLAYED_COLUMN,            # a game completed
    "c7_total_coin_in_credits",     # a wager was taken (catches the above)
    "c7_total_coin_out_credits",    # the machine paid a win to the credit
                                    # meter
)
# AND WHAT IS DELIBERATELY NOT HERE, because each would split a segment
# his rule says must stay whole -- *"10 bills and 2 tickets inserted
# without a game play is one money movement"*:
#
#   the drop meters        money going to the box. A bill being stacked
#                          moves them, and a bill is a money MOVEMENT,
#                          not play.
#   the jackpot meter      an attendant can pay an earlier jackpot
#                          minutes later, so its delta is decoupled from
#                          the moment of play it belongs to.
#   ticket / bill / AFT    the movements themselves.
#   current credits        a gauge, and money in moves it.

# THE CREDIT GAUGE, FROM C-7. The operator, 2026-12-02: *"c7 table has
# everything in it including sm_current_credits -- all the other meters
# polled are just for verification. All others can be removed from
# polling but c7 is carrying everything we need."* And the poller already
# quotes him from 2026-11-13: *"C7 must become our main while meter sweep
# is there to verify/crosscheck/fallback."*
#
# MeterCode 0x0C is the same gauge LP 0x1A returns -- the poller has
# cross-checked the pair every cycle since November
# (`SINGLE_VS_C7_PAIRS`). So the session rules do not NEED the LP 0x1A
# sampler: the reading is already in the snapshot every cycle, at
# --table-c7-interval 0, which is what both units run. The sampler stays
# as the fresher source where it is enabled; it is no longer a
# precondition for having sessions at all.
CURRENT_CREDITS_COLUMN = "c7_current_credits"

# The restricted portion of the balance. Read by S-01 so that a cashout
# which prints only the CASHABLE ticket cannot close a session under a
# customer who is still playing the rest. Named once, here, beside the
# meter that decides a segment.
RESTRICTED_CREDITS_COLUMN = "c7_current_restricted_credits"


def read_activity(conn: sqlite3.Connection) -> tuple[int | None, int | None]:
    """(games played as of the last cycle, the params version then).

    Either may be None on a gateway whose first cycle has not run. None is
    NOT zero: a first reading is a baseline, never movement.
    """
    try:
        row = conn.execute(
            "SELECT last_games_played, params_version FROM activity_state "
            "WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None, None
    if row is None:
        return None, None
    return ((None if row[0] is None else int(row[0])),
            (None if row[1] is None else int(row[1])))


def write_activity(conn: sqlite3.Connection, *, games: int | None,
                   params_version: int | None,
                   now: str | None = None) -> None:
    """Record this cycle's baseline. UPDATE, never INSERT OR REPLACE.

    The same lesson as `segment_state`: a whole-row rewrite here would
    discard whatever else the row carries the day another column is added
    to it, and this row's whole purpose is to survive.
    """
    conn.execute(
        "UPDATE activity_state SET last_games_played = ?, "
        "params_version = ?, updated_at = ? WHERE id = 1",
        (games, params_version, now or utc_now()))


# A mark below any possible games count: the reserve is over. Distinct
# from NULL, which means no reserve start was recorded and so holds.
_RESERVE_OVER = -1


def stamp_is_current(conn: sqlite3.Connection, table: str,
                     column: str) -> bool:
    """Was the value this stamp was taken with read from THIS cabinet?

    Every stamp in this module is read through here, so the rule is
    written once: REFUSE ONLY ON A KNOWN CHANGE -- both epochs read, and
    different. An unknown epoch on either side is not evidence of a swap
    (a database from before the column, or a gateway that has not
    resolved its epoch yet), and treating unknown as "different" would
    stop the net working and stop every segment advancing for ever. A
    first version did exactly that and broke three tests that had no
    epoch set up. The danger is a change that is KNOWN, not an absence.
    """
    try:
        row = conn.execute(f"SELECT {column} FROM {table} "
                           "WHERE id = 1").fetchone()
    except sqlite3.Error:
        return True
    stored = None if row is None or row[0] is None else int(row[0])
    live = current_epoch(conn)
    if stored is None or live is None:
        return True
    return stored == live


def baselines_are_this_machines(conn: sqlite3.Connection) -> bool:
    """Do `segment_state`'s baselines belong to the cabinet in front of us?

    A gateway carries its database across a swap, so the answer is no the
    first time it polls a different cabinet. Everything differenced
    against those baselines -- the reconciliation net and the segment
    boundary marks -- has to stand down and re-baseline instead.

    IT REFUSES ONLY ON A KNOWN CHANGE: both epochs read, and different.
    An UNKNOWN epoch on either side is not evidence of a swap -- it is a
    database from before this column, or a gateway that has not resolved
    its epoch yet -- and treating unknown as "different" would stop the
    net working and stop every segment advancing for ever. A first
    version did exactly that and broke three tests that had no epoch set
    up; the danger is a change that is KNOWN, not an absence.
    """
    return stamp_is_current(conn, "segment_state", "baseline_epoch")


def _stamp_baseline_epoch(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("UPDATE segment_state SET baseline_epoch = ? "
                     "WHERE id = 1", (current_epoch(conn),))
    except sqlite3.Error:
        pass


def _reserve_is_over(conn: sqlite3.Connection,
                     games_now: int | None) -> bool:
    """Has a game been played since the reserve began?

    A cabinet out of service cannot be played, so a game ABOVE the mark
    taken when the reserve started is positive evidence that the reserve
    has ended. No mark means nothing recorded a reserve start -- then the
    hold stands, which is the conservative answer and keeps his *"days if
    necessary"* intact.
    """
    if not stamp_is_current(conn, "activity_state", "reserve_epoch"):
        # THE MARK IS ANOTHER CABINET'S. Not "the reserve is still on",
        # which is what a missing mark means: this cabinet was never
        # reserved, so its timers must run normally. Returning False here
        # is what froze a session on 244 against 247's mark of 50,000.
        return True
    try:
        row = conn.execute("SELECT reserve_games_mark FROM activity_state "
                           "WHERE id = 1").fetchone()
    except sqlite3.Error:
        return False
    if row is None or row[0] is None or games_now is None:
        return False
    return int(games_now) > int(row[0])


def mark_reserve_start(conn: sqlite3.Connection, games_now: int | None,
                       now: str | None = None) -> None:
    """Record the games count a reserve began at. Called beside the
    `reserve_on` row, so the two cannot disagree."""
    try:
        conn.execute("UPDATE activity_state SET reserve_games_mark = ?, "
                     "reserve_epoch = ?, updated_at = ? WHERE id = 1",
                     (None if games_now is None else int(games_now),
                      current_epoch(conn), now or utc_now()))
    except sqlite3.Error:
        pass


def read_standing_card(conn: sqlite3.Connection) -> tuple[str | None,
                                                           str | None]:
    """(the card in the reader now, when it went in), or (None, None).

    Machine-level and outside any session, because that is what physical
    presence is.
    """
    if not stamp_is_current(conn, "activity_state", "card_epoch"):
        # A card cannot be standing in the reader of a cabinet that was
        # not here when it went in. Whatever became of the customer
        # holding it, this is not the machine it was inserted into, and
        # the carve-out that claims leftover credits for the previous
        # owner must not fire on it.
        return None, None
    try:
        row = conn.execute(
            "SELECT card_number, card_in_at FROM activity_state "
            "WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None, None
    return (None, None) if row is None else (row[0], row[1])


def write_standing_card(conn: sqlite3.Connection, *, card_number: str | None,
                        card_in_at: str | None,
                        now: str | None = None) -> None:
    """Record or clear the card in the reader. UPDATE, never a rewrite."""
    conn.execute(
        "UPDATE activity_state SET card_number = ?, card_in_at = ?, "
        "card_epoch = ?, updated_at = ? WHERE id = 1",
        (card_number, card_in_at, current_epoch(conn), now or utc_now()))


# Which column holds each play meter's value as of the last boundary.
BOUNDARY_MARKS: dict[str, str] = {
    GAMES_PLAYED_COLUMN: "games_at_boundary",
    "c7_total_coin_in_credits": "coin_in_at_boundary",
    "c7_total_coin_out_credits": "coin_out_at_boundary",
}


def read_boundary_marks(conn: sqlite3.Connection) -> dict[str, int | None]:
    """Each play meter as it stood at the last segment boundary.

    A missing column reads as None rather than raising, so a database
    that has not been through the migration still works -- it simply
    votes with the one meter it has.
    """
    out: dict[str, int | None] = {meter: None for meter in PLAY_METERS}
    if not baselines_are_this_machines(conn):
        # A SWAP OR A RAM CLEAR. These marks are the previous cabinet's
        # lifetime counters, and a vote against them is meaningless in
        # both directions: against a BUSIER cabinet every meter looks to
        # have leapt, and against a QUIETER one no meter can ever rise
        # above the mark again -- so every money movement would collapse
        # into one segment until the new cabinet outlived the old one.
        # No marks, so no votes, and `advance_segment` re-marks from this
        # reading.
        return out
    for meter, column in BOUNDARY_MARKS.items():
        try:
            row = conn.execute(
                f"SELECT {column} FROM segment_state WHERE id = 1").fetchone()
        except sqlite3.Error:
            continue
        if row is not None and row[0] is not None:
            out[meter] = int(row[0])
    return out


def read_segment(conn: sqlite3.Connection) -> tuple[int, int | None]:
    """(current segment number, games-played at its boundary)."""
    row = conn.execute(
        "SELECT segment_seq, games_at_boundary FROM segment_state "
        "WHERE id = 1").fetchone()
    if row is None:
        return 1, None
    return int(row[0]), (None if row[1] is None else int(row[1]))


def segment_for_money(conn: sqlite3.Connection, snap: Snapshot,
                      now: str | None = None) -> int:
    """The segment a MONEY movement belongs to. See `advance_segment`."""
    return advance_segment(conn, snap, now=now)


def advance_segment(conn: sqlite3.Connection, snap: Snapshot,
                    force: bool = False,
                    now: str | None = None) -> int:
    """The segment a boundary row belongs to, advancing it when it should.

    FOUR KINDS OF ROW ADVANCE IT, and the operator settled the last two on
    2026-12-02 after this side argued against one of them:

        a money movement   when a play meter moved since the last
                           boundary. His rule: *"10 bills and 2 tickets
                           inserted without a game play is one money
                           movement."*
        a CARD IN OR OUT   same test, BOTH directions. *"That's true...
                           but the real reason for that split is because
                           we'll make gateway to assign the session to the
                           card owner"* for the insertion, and *"Both in
                           and out should start new segment"* on
                           2026-12-03 for the removal -- each after this
                           side had argued against it. The insertion
                           splits play that belongs to nobody from play
                           that belongs to that card. The removal is the
                           BEST MARKER there will ever be for the
                           leftover-credit case: the customer pulls the
                           card and walks, the next person plays the
                           credit without adding money, and no money
                           movement marks that handover at all.
        a SPLIT (S-09)     ALWAYS, `force=True`, play or no play. His
                           reason: *"New segment for new gaming date is
                           for floors that are operating 24 hours and for
                           us to calculate the daily win/loss of the
                           customer. New gaming date ends previous day's
                           win/loss and starts win/loss from zero."* A
                           day's play must never sit in a segment that
                           opened on the previous day, and that is true
                           whether or not anybody had played yet when the
                           date rolled.
        a session OPEN     it shares the number its own money movement
                           created, which is the ordering in
                           `record_movement` rather than a test here.

    WHAT DOES NOT ADVANCE IT, each for a stated reason:

        reserve on / off   an attendant putting a machine out of service
                     is neither play nor a change of owner.
        a session CLOSE    the next session's open takes the number its
                     own money creates, so advancing here would leave an
                     empty segment behind.

    Operator, 2026-12-02: *"For me 10 bills and 2 tickets inserted without
    a game play is one money movement. What I meant was, money inserted,
    game played; it is one session until next money movement."* So:

        a money movement starts a NEW segment if and only if at least one
        game has been played since the previous money movement.

    **AND "A GAME WAS PLAYED" IS EVIDENCED BY EVERY C-7 METER THAT ONLY
    MOVES ON PLAY, not by the games counter alone** -- his instruction of
    2026-12-02: *"segment boundary asking 'has a game been played since
    the last money movement?' Also should check c7 meters delta."* The
    counter alone has a hole: `total coin in` moves when the wager is
    TAKEN and `games played` only when the game COMPLETES, so a game
    interrupted between the two took the customer's money and incremented
    nothing. See `PLAY_METERS` for the three that vote and for why the
    drop and jackpot meters are deliberately kept out.

    Decided here, at insert, and written into the row -- never revisited,
    because the row is write-once.

    A MOVEMENT HAS TWO ROLES, and a reader must know which this number
    means. A money movement both ENDS the stretch of play before it and
    BEGINS the next. The convention here, matching Fable's diagram:

        a ledger row with segment_seq N OPENS segment N,
        and therefore CLOSES segment N-1.

    So, for Fable's per-segment win/loss, segment N's meter delta is

        (the C-7 on the row with segment_seq N+1)
      - (the C-7 on the row with segment_seq N)

    and for the last, still-open segment the closing side is the session's
    `close` row, or `meters_current` while it is still running. On the
    operator's own example

        bill, bill, ticket_in | play | bill | play | jackpot | play | ticket_out

    the rows number 1, 1, 1, 2, 3, 4: the three opening movements are one
    boundary, and the final ticket_out closes segment 3 while opening a
    fourth that no play has entered yet.

    WHEN NO PLAY METER CAN VOTE the segment does NOT advance. A meter
    votes only if both its boundary mark and this reading are known, and
    only if it went UP -- a meter that went down is a RAM clear, not play.
    A C-7 sweep that could not be read must not invent a boundary; the
    movements then group together, which is the same answer as "no game
    was played" and is the conservative one. `meters_source` on the row
    says the reading was unavailable, so a reader can see why.
    """
    segment, _games_mark = read_segment(conn)
    marks = read_boundary_marks(conn)

    # EVERY PLAY METER VOTES, and one is enough. Positive evidence only:
    # a meter can vote only if BOTH its mark and this reading are known,
    # and only if it went UP -- a meter that went down is a RAM clear, not
    # play. No meter able to vote means no advance, which is the same
    # answer as "no game was played" and is the conservative one.
    now_values: dict[str, int | None] = {}
    moved: list[str] = []
    for meter in PLAY_METERS:
        raw = snap.values.get(meter) if snap.known else None
        value = None if raw is None else int(raw)
        now_values[meter] = value
        mark = marks.get(meter)
        if value is not None and mark is not None and value > mark:
            moved.append(meter)
    if moved or force:
        segment += 1
    # UPDATE, never INSERT OR REPLACE. This row also carries the RTE
    # accumulators, and OR REPLACE rewrites the WHOLE ROW -- so the
    # first version of this function silently reset every RTE total to
    # zero on each money movement, which is to say it zeroed the money
    # reconciliation data at exactly the boundary that needed it. Caught
    # by test_THE_MISSING_EVENTS_MEASURE reading 0 games seen out of 37.
    sets, binds = ["segment_seq = ?"], [segment]
    for meter, column in BOUNDARY_MARKS.items():
        value = now_values.get(meter)
        if value is None:
            # Leave the old mark alone rather than blanking it. A sweep
            # that could not read this meter must not erase the baseline
            # the NEXT comparison needs -- the same rule the activity
            # baseline follows.
            continue
        sets.append(f"{column} = ?")
        binds.append(value)
    sets.append("baseline_epoch = ?")
    binds.append(current_epoch(conn))
    sets.append("updated_at = ?")
    binds.append(now or utc_now())
    try:
        conn.execute(f"UPDATE segment_state SET {', '.join(sets)} "
                     f"WHERE id = 1", binds)
    except sqlite3.Error:
        # A pre-migration database has only games_at_boundary. Fall back
        # to the two columns that have always existed rather than losing
        # the segment advance.
        conn.execute(
            "UPDATE segment_state SET segment_seq = ?, updated_at = ? "
            "WHERE id = 1", (segment, now or utc_now()))
        if now_values.get(GAMES_PLAYED_COLUMN) is not None:
            conn.execute(
                "UPDATE segment_state SET games_at_boundary = ? WHERE id = 1",
                (now_values[GAMES_PLAYED_COLUMN],))
    return segment


def note_reserve(conn: sqlite3.Connection, *, snap: Snapshot,
                 occurred_at: str, on: bool, epoch_id: int | None = None,
                 credit: int | None = None,
                 now: str | None = None) -> int:
    """A reserve started or ended: `reserve_on` / `reserve_off`.

    Written whether or not a session is open, because a reserved cabinet
    with zero credit still needs the server's reminder -- so `session_seq`
    is NULL when nothing is open.

    A reserve has no cabinet-side timeout and ends only when somebody
    clears it through the attendant menu, so one left standing is a real
    operational risk and worth a reminder. Raising that reminder is the
    server's job, from these rows; the gateway only says what it saw.
    """
    live = read_live(conn)
    if on:
        # The mark the idle-timer hold is measured against, taken from the
        # SAME reading the row carries, so a games jump arriving in this
        # cycle cannot look like play that postdates the reserve.
        mark_reserve_start(conn, snap.values.get(GAMES_PLAYED_COLUMN),
                           now=now)
    else:
        # An explicit reserve_off -- which the gateway never writes itself,
        # but the server can push through `take_inbox`. The mark goes
        # BELOW any possible count rather than to NULL, because NULL means
        # "no reserve recorded" and would hold the timers instead of
        # releasing them.
        mark_reserve_start(conn, _RESERVE_OVER, now=now)
    return write_session_event(
        conn, session_seq=live.session_seq if live.open else None,
        kind="reserve_on" if on else "reserve_off",
        occurred_at=occurred_at, snap=snap,
        segment_seq=read_segment(conn)[0], epoch_id=epoch_id, credit=credit,
        card_number=live.card_number if live.open else None,
        rule="A54-reserve", params_version=live.params_version, now=now)


# --- RTE, accumulated --------------------------------------------------------

GAME_START = 0x7E   # 12.5.3
GAME_END = 0x7F     # 12.5.4

_RTE_TOTALS = ("rte_total_games", "rte_total_wager_cents",
               "rte_total_win_credits", "rte_total_win_cents",
               "rte_total_wins_unconverted", "rte_total_overmax_games",
               "rte_total_overmax_credits", "rte_total_overmax_cents")


def read_rte_totals(conn: sqlite3.Connection) -> dict:
    """The running totals, as they stand. Copied onto every row at insert."""
    row = conn.execute(
        f"SELECT {', '.join(_RTE_TOTALS)} FROM segment_state WHERE id = 1"
    ).fetchone()
    if row is None:
        return {name: None for name in _RTE_TOTALS}
    # NULL is passed THROUGH, never coerced to 0. See install_schema.
    return {name: (None if v is None else int(v))
            for name, v in zip(_RTE_TOTALS, row)}


def note_rte_event(conn: sqlite3.Connection, code: int,
                   fields: dict | None, now: str | None = None) -> None:
    """Accumulate one RTE game event. Called from the poller's own event
    recorder, with the fields it has already decoded.

    Why it is worth doing at all: the event stream is what a
    player-tracking figure is conventionally computed from, and it is the
    part that goes missing. Holding it against the meter deltas per
    segment is how "events missing" becomes a NUMBER rather than a
    suspicion.

    `rte_total_games` counts game STARTS, not ends -- Fable's condition 1, and
    it is the right end to count: the C-7 games-played meter moves when a
    game is initiated, so starts are what it can be held against. A C-7
    delta of 40 against 37 starts says three events were lost, which no
    money figure shows as plainly. Fable's reason for insisting on the
    count: sums alone can agree by accident, a count rarely does. An
    event-derived sum that nothing is ever compared against is a figure
    with no error bar, and anything computed from it inherits that.

    DOES NOTHING WHILE THE ACCUMULATORS ARE UNARMED. Every UPDATE below
    carries `AND rte_total_games IS NOT NULL`, so a gateway running without
    --rte keeps NULL for ever even if an RTE-shaped event somehow
    arrives. The first version used COALESCE alone, which ARMED the
    counter on the first event and so turned "nobody was counting" into
    "one game" -- the exact confusion Fable's condition 3 exists to
    prevent. Caught by test_NULL_not_ZERO_when_RTE_is_not_running.

    Never raises, and never guesses. An event carrying no usable payload
    advances nothing. A win with no known denomination is counted in
    `rte_total_wins_unconverted` rather than converted on an assumption -- the
    operator's standing rule, *"i prefer false refusal than falsely
    accepting an outcome unknown"*, applied to a conversion factor.
    """
    # Sessions off means the table does not exist, which snapshot_fields
    # reports as an empty tuple. Checked here so the poller's event
    # recorder can call this unconditionally rather than issuing a
    # failing UPDATE against a table that is not there.
    if not snapshot_fields(conn):
        return
    if not isinstance(fields, dict) or code not in (GAME_START, GAME_END):
        return
    try:
        if code == GAME_START:
            wager = fields.get("wager_cents")
            credits = fields.get("credits_wagered")
            sets = []
            binds: list = []
            if isinstance(wager, int):
                sets.append(
                    "rte_total_wager_cents = COALESCE(rte_total_wager_cents, 0) + ?")
                binds.append(wager)
            # The conversion factor for a LATER game end, derived from two
            # fields of this event rather than from a denomination table.
            # Only when it divides exactly: a non-integral cents-per-credit
            # would mean the two fields disagree, and a factor guessed from
            # a disagreement is worse than no factor.
            if (isinstance(wager, int) and isinstance(credits, int)
                    and credits > 0 and wager % credits == 0):
                sets.append("cents_per_credit = ?")
                binds.append(wager // credits)
            # THE COUNT is here, on the start, for the reason in the
            # docstring: the games-played meter moves when a game is
            # initiated, so this is the number it can be held against.
            sets.append("rte_total_games = rte_total_games + 1")

            # THE OVER-MAX CHECK. A wager larger than the selected game's
            # configured max bet is not a wager the paytable can produce,
            # so it is a cabinet fault or a changed configuration -- and
            # loyalty computed from it is wrong in the customer's favour,
            # which is the operator's reason for wanting it caught.
            #
            # Only ever against a limit that was actually READ. With
            # max_bet NULL no check is made and nothing is counted: a
            # wager called excessive against a limit nobody read would
            # raise an alarm about the gateway's own ignorance.
            over = _overmax_excess(conn, credits)
            if over is not None:
                sets.append(
                    "rte_total_overmax_games = rte_total_overmax_games + 1")
                sets.append("rte_total_overmax_credits = "
                            "rte_total_overmax_credits + ?")
                binds.append(over)
                # And in MONEY, converted HERE with this game's own
                # factor. It cannot be done later: on a multi-denom
                # cabinet a summed credit figure has no single rate.
                # `wager` and `credits` are this event's own two fields,
                # so the factor is exact rather than looked up -- and
                # when they do not divide evenly the excess stays in
                # credits only, because a money figure from a
                # disagreement is worse than none.
                if (isinstance(wager, int) and isinstance(credits, int)
                        and credits > 0 and wager % credits == 0):
                    sets.append("rte_total_overmax_cents = "
                                "rte_total_overmax_cents + ?")
                    binds.append(over * (wager // credits))
            conn.execute(
                f"UPDATE segment_state SET {', '.join(sets)}, "
                f"updated_at = ? WHERE id = 1 AND rte_total_games IS NOT NULL",
                binds + [now or utc_now()])
            return

        win = fields.get("game_win")
        if not isinstance(win, int):
            return
        row = conn.execute(
            "SELECT cents_per_credit FROM segment_state WHERE id = 1"
        ).fetchone()
        factor = None if row is None or row[0] is None else int(row[0])
        if factor is None:
            conn.execute(
                "UPDATE segment_state SET "
                "rte_total_win_credits = COALESCE(rte_total_win_credits, 0) + ?, "
                "rte_total_wins_unconverted = "
                "COALESCE(rte_total_wins_unconverted, 0) + 1, "
                "updated_at = ? WHERE id = 1 AND rte_total_games IS NOT NULL",
                (win, now or utc_now()))
        else:
            conn.execute(
                "UPDATE segment_state SET "
                "rte_total_win_credits = COALESCE(rte_total_win_credits, 0) + ?, "
                "rte_total_win_cents = COALESCE(rte_total_win_cents, 0) + ?, "
                "updated_at = ? WHERE id = 1 AND rte_total_games IS NOT NULL",
                (win, win * factor, now or utc_now()))
    except sqlite3.Error:
        # Reconciliation data is diagnostics. It must never abort the
        # cycle that is recording the event itself.
        return


# --- the over-max bet check --------------------------------------------------

# The meter carrying which game the cabinet currently has selected.
SELECTED_GAME_COLUMN = "sm_selected_game_number"


def set_max_bet(conn: sqlite3.Connection, *, max_bet: int | None,
                game: int | None, source: str,
                now: str | None = None) -> None:
    """Record the max bet the over-max check will compare against.

    Written from the poll cycle, which is the only place that knows both
    the selected game (a meter) and the cabinet's configuration (an
    interrogation row). `max_bet` None disables the check, and that is a
    real state rather than a failure: a wager must never be called
    excessive against a limit nobody read.
    """
    conn.execute(
        "UPDATE segment_state SET max_bet = ?, max_bet_game = ?, "
        "max_bet_source = ?, updated_at = ? WHERE id = 1",
        (max_bet, game, source if max_bet is not None else None,
         now or utc_now()))


def max_bet_in_force(conn: sqlite3.Connection, values: dict) -> tuple:
    """(max_bet, game_number, source) for the cabinet as it stands now.

    PER-GAME FIRST, machine-level second. A multi-denom cabinet's games
    have different max bets, so the machine-level value from LP 0x1F is a
    fallback for the stretch before any game has been selected -- never
    the preferred answer, because on such a cabinet it would call a
    legitimate high-denomination wager excessive.

    Returns (None, None, "unknown") when neither is available, which
    disables the check rather than guessing a limit.
    """
    selected = values.get(SELECTED_GAME_COLUMN)
    if isinstance(selected, int) and selected > 0:
        row = conn.execute(
            "SELECT g.max_bet FROM interrogation_games g "
            "JOIN interrogations i ON i.id = g.interrogation_id "
            "WHERE g.game_number = ? AND g.max_bet IS NOT NULL "
            "ORDER BY i.id DESC LIMIT 1", (int(selected),)).fetchone()
        if row and row[0] is not None:
            return int(row[0]), int(selected), "per-game (LP 0x53)"
    row = conn.execute(
        "SELECT machine_max_bet FROM interrogations "
        "WHERE machine_max_bet IS NOT NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row and row[0] is not None:
        return int(row[0]), None, "machine (LP 0x1F)"
    return None, None, "unknown"


def refresh_max_bet(conn: sqlite3.Connection, values: dict,
                    now: str | None = None) -> tuple:
    """Look the limit up and store it. Never raises."""
    try:
        max_bet, game, source = max_bet_in_force(conn, values)
        set_max_bet(conn, max_bet=max_bet, game=game, source=source, now=now)
        return max_bet, game, source
    except sqlite3.Error:
        return None, None, "unknown"


def _overmax_excess(conn: sqlite3.Connection,
                    credits_wagered) -> int | None:
    """By how much this wager exceeds the max bet in force, or None.

    None means "no finding", and covers both "within the limit" and "no
    limit was read" -- the caller counts nothing either way. The two are
    distinguishable on the row itself: `rte_total_overmax_games` NULL
    means the accumulators were never armed, 0 means they were armed and
    nothing exceeded, and `segment_state.max_bet_source` says whether a
    limit was in force at all.
    """
    if not isinstance(credits_wagered, int) or credits_wagered <= 0:
        return None
    try:
        row = conn.execute(
            "SELECT max_bet FROM segment_state WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    limit = int(row[0])
    if limit <= 0 or credits_wagered <= limit:
        return None
    return credits_wagered - limit


def overmax_warning(conn: sqlite3.Connection) -> str | None:
    """A line for the poller to print, ONLY when the count has just moved.

    Loud on purpose. The host system sees the finding through the drained
    row; this line is for whoever is reading the gateway's own output at
    the time.
    """
    try:
        row = conn.execute(
            "SELECT rte_total_overmax_games, rte_total_overmax_credits, "
            "max_bet, max_bet_game, max_bet_source, "
            "overmax_warned_at_count FROM segment_state "
            "WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None or not row[0]:
        return None
    games, excess, limit, game, source, warned = row
    if warned is not None and games <= warned:
        return None
    try:
        conn.execute("UPDATE segment_state SET overmax_warned_at_count = ? "
                     "WHERE id = 1", (games,))
    except sqlite3.Error:
        return None
    where = f"game {game}" if game is not None else "the machine"
    return (f"*** OVER-MAX BET: a wager exceeded the max bet of {limit} "
            f"configured for {where} ({source}). {games} so far this run, "
            f"{excess} credits of excess in total. A wager above the "
            f"paytable's maximum is a cabinet fault or a changed "
            f"configuration, and any loyalty computed from it is too "
            f"high. The CMS sees this on the drained row.")


# --- the one entry point a money path may call -------------------------------

def record_movement(conn: sqlite3.Connection, *, movement: str,
                    amount_cents: int | None, occurred_at: str,
                    values: dict | None = None,
                    polled_at: str | None = None,
                    reference: str | None = None,
                    origin: str | None = None,
                    epoch_id: int | None = None,
                    mono: float | None = None,
                    now: str | None = None) -> int | None:
    """Ledger one money movement. Returns the row id, or None.

    **THIS IS THE ONLY FUNCTION A MONEY PATH CALLS, and it NEVER RAISES.**
    It is invoked from beside the INSERT that records a ticket, a handpay
    or an AFT completion -- paths the operator describes as working in
    harmony -- so a fault in the ledger must cost a ledger row and
    nothing else. The money row is already committed by then; this adds
    a second record of it and can only subtract from itself.

    Returns None for three different reasons, and the caller treats them
    alike:

      * sessions are off (`install_schema` has not run);
      * this movement is already ledgered -- the UNIQUE index on
        (movement, reference) rejected it. **That is the normal case on a
        re-read**, because ticket_out_history is re-read on every drain
        and on recovery, and it is why the index exists;
      * something failed, which is logged by the caller's own wrapper.

    `values` is the reading the cycle already holds. Omitted, the
    snapshot is read from `meters_current` instead -- still a local
    SELECT, never a poll.

    `mono` MATTERS WHENEVER THE CALLER IS NOT ON `time.monotonic()`, and
    the hazard is real rather than theoretical. This function can OPEN a
    session, and the open stamps `opened_mono` and `last_activity_mono`
    -- the clock every idle timer measures from. `evaluate` is handed the
    poller's own `monotonic_fn()`, which is an INJECTABLE default
    (`sql_poll_logger.py`, `monotonic_fn=time.monotonic`): drive the
    poller with a fake clock and leave this at None, and the session
    opens on the real clock while its timers are read against the fake
    one, so they fire at once or never. Found 2026-12-02 by a test that
    passed or failed depending on the container's UPTIME -- which is the
    kind of flake that gets dismissed as infrastructure later.

    The poller's own ledger call sites are five levels down from where
    `monotonic_fn` is in scope and are NOT threaded yet; at the default
    clock they agree, so production is unaffected. Anything driving this
    with another clock must pass `mono`.
    """
    if not snapshot_fields(conn):
        return None
    try:
        if values is not None:
            snap = snapshot_from_values(values, polled_at or now or utc_now())
        else:
            snap = snapshot_from_current(conn)
        live = read_live(conn)
        # THE SECOND OPEN TRIGGER (S-16), and it belongs here rather than
        # in `evaluate` because this is where the gateway learns that
        # money arrived. The operator, 2026-12-02: a session opens on a
        # money-in row with none open, or on the games-played meter
        # moving. Opened BEFORE the money row is written so the money
        # lands inside the session it paid for, in the segment that
        # session starts with -- a row written first and attributed after
        # would carry session_seq NULL for ever, because it can never be
        # updated.
        #
        # A `recovered` row is excluded: it is a record read back from the
        # machine's history after a gateway was REPLACED, so its money
        # moved while a previous unit was live. Opening a session now from
        # a ticket printed last week would be a fiction. (It is a
        # ticket_out in practice and so not a money-in at all; the
        # exclusion is here to stay true if that ever changes.) A
        # `meter_delta` row IS eligible: the money really did arrive and
        # the event was simply never seen, which is the one case the net
        # exists to catch.
        # THE EPOCH, when the caller did not name one. See `current_epoch`:
        # the poller's five money paths have no `state` in scope, so
        # without this every ledger row is attached to no epoch at all.
        if epoch_id is None:
            epoch_id = current_epoch(conn)
        standing = credit_now(conn, snap)
        # A credit reading must exist from SOME source before a session can
        # be opened here -- `credit_now` takes the LP 0x1A sampler or C-7's
        # own gauge. Every rule that CLOSES a session reads the balance, so
        # a session opened with no source for it could never be closed, and
        # an unbounded open session is a record that is WRONG rather than
        # absent. The money is never at risk either way: the ledger row is
        # machine-level and is written regardless. Since C-7 supplies the
        # reading every cycle this now means only "the C-7 sweep has not
        # completed once".
        #
        # The open itself is below, inside the savepoint, so that a
        # duplicate movement cannot mint a session.
        conn.execute("SAVEPOINT ledger_row")
        try:
            # THE SEGMENT, DECIDED ONCE for this movement, and BEFORE the
            # open -- that order is what puts the session's open row in
            # the segment its own money created rather than the previous
            # customer's. Inside the savepoint because advancing is what
            # the savepoint protects: a duplicate rejected by the UNIQUE
            # index must not leave the boundary invented.
            segment = segment_for_money(conn, snap, now=now)
            # The open goes inside too, and that is deliberate. If this
            # movement turns out to be ALREADY LEDGERED -- the normal case
            # when ticket_out_history is re-read -- then the session it
            # would have opened was opened by the original, so the
            # rollback must take the open, the segment advance and the
            # session number with it. Otherwise a re-read would mint a
            # second session and burn a number.
            if (not live.open and movement in MONEY_IN_MOVEMENTS
                    and origin != ORIGIN_RECOVERED
                    and standing is not None):
                _games, version = read_activity(conn)
                card, card_at = read_standing_card(conn)
                live = open_session(
                    conn, snap=snap, occurred_at=occurred_at,
                    credit=standing,
                    params=SessionParams(version=version or 0),
                    rule="S-16-money-in", epoch_id=epoch_id,
                    card_number=card, card_in_at=card_at,
                    segment_seq=segment, mono=mono, now=now)
            row_id = write_money_event(
                conn, movement=movement, occurred_at=occurred_at, snap=snap,
                amount_cents=amount_cents, epoch_id=epoch_id,
                session_seq=live.session_seq if live.open else None,
                reference=reference, origin=origin, credit=live.last_credit,
                segment_seq=segment, now=now)
        except Exception:
            conn.execute("ROLLBACK TO ledger_row")
            raise
        finally:
            conn.execute("RELEASE ledger_row")
        return row_id
    except sqlite3.IntegrityError:
        # The UNIQUE index did its job: this movement is already
        # ledgered. **Not an error** -- ticket_out_history is re-read on
        # every drain and on recovery, so this is the normal case, and
        # the segment is unchanged because of the savepoint above.
        return None
    except Exception:                                           # noqa: BLE001
        return None


# --- the net under the event paths (Fable's suggestion 1) --------------------

# Each money movement and the C-7 meter that must account for it.
#
# THE OPERATOR'S HARD LIMIT ON THIS, and it is why every entry is `c7_`:
# *"if you're referring to c7 table, it's okay. If it's other type of
# meter polling; I am against because it costs too much."* So this reads
# the C-7 values the cycle ALREADY HOLDS and nothing else. No `sm_`,
# `lp19_`, `lp1c_` or `lp50_` poll may be added or brought forward for
# it, and a movement with no C-7 meter is simply not checked.
#
# `None` means exactly that: no C-7 meter accounts for this movement on
# its own, so it is never reconciled rather than reconciled against the
# wrong meter.
#
#   bill_in     credits from bills accepted. On a gateway-validator
#               cabinet this meter stays ZERO and AFT-in carries the
#               value instead -- so a zero delta here is not evidence of
#               a missed bill, it is the other cash path working.
#   handpay     cancelled credits paid by hand. NOT total_hand_paid,
#               which includes jackpots and would double-count them.
#   jackpot     progressive and attendant-paid wins.
MONEY_METERS: dict[str, str | None] = {
    "bill_in": "c7_total_credits_from_bills_accepted",
    "ticket_in": "c7_total_ticket_in_credits",
    "ticket_out": "c7_total_ticket_out_credits",
    "handpay": "c7_total_hand_paid_cancelled_credits",
    "jackpot": "c7_total_jackpot_credits",
    "aft_in": "c7_total_electronic_transfers_to_gaming_machine_credits",
    "aft_out": "c7_total_electronic_transfers_to_host_credits",
}

# A residual below this many credits is not worth a row. One credit of
# rounding between a cents amount and a credits meter is not a missing
# movement, and a ledger full of one-credit residuals is a ledger nobody
# reads.
MIN_RESIDUAL_CREDITS = 1


def _meters_at_last_check(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT meters_at_check FROM segment_state WHERE id = 1").fetchone()
    if row is None or not row[0]:
        return {}
    try:
        import json
        loaded = json.loads(row[0])
        return loaded if isinstance(loaded, dict) else {}
    except (TypeError, ValueError):
        return {}


def reconcile_to_meters(conn: sqlite3.Connection, values: dict, *,
                        now: str | None = None) -> list[str]:
    """Hold the ledger against the money meters. Fable's suggestion 1.

    **WHY THIS IS THE MOST IMPORTANT PART OF THE LEDGER.** Every caller
    wired into the poller is an EVENT path, and the whole reason this
    design exists is that events get lost. Without a net underneath, a
    lost `0x4F` costs the bill entirely: no ledger row, no segment
    boundary, and a stretch of play attributed to the wrong segment.

    With it, a lost event costs **the exact MOMENT of the movement,
    never the movement**. The amount comes from the meter and is exact;
    the time is only as fine as the sweep, which is what
    `origin='meter_delta'` tells a reader.

    It is also **the only bill-in source on a cabinet with RTE off**,
    where `0x4F` carries no payload at all.

    POLLS NOTHING: `values` is the reading the cycle already took. And
    it reads C-7 columns only -- the operator's limit, because other
    meter polling costs too much.

    Returns the lines to log. Never raises.
    """
    if not snapshot_fields(conn):
        return []
    import json
    try:
        previous = _meters_at_last_check(conn)
        current = {m: values.get(col) for m, col in MONEY_METERS.items()
                   if col and isinstance(values.get(col), int)}
        if not current:
            return []
        same_machine = baselines_are_this_machines(conn)
        if not previous or not same_machine:
            # First sweep of the run: nothing to difference against, and
            # a delta from zero would invent the machine's whole life as
            # one movement. Record the baseline and say nothing.
            #
            # AND THE SAME FOR A NEW EPOCH, which is what a gateway SWAP
            # looks like from here. The gateway keeps its database, so the
            # baseline is the PREVIOUS cabinet's lifetime meters; measured
            # 2026-12-05, differencing a busier cabinet against them
            # invented a single bill_in of 324,000 credits that never
            # moved. A RAM clear opens an epoch too, so it is covered by
            # the same test.
            conn.execute(
                "UPDATE segment_state SET meters_at_check = ?, "
                "meters_at_check_at = ? WHERE id = 1",
                (json.dumps(current, sort_keys=True), now or utc_now()))
            if previous and not same_machine:
                # THE BOUNDARY MARKS GO TOO, and they have to go HERE.
                # One `baseline_epoch` column covers every baseline on this
                # row, and the net re-baselines on the cycle of the swap
                # while the marks are only re-taken at the next money
                # movement. So stamping the epoch here without clearing
                # them left the PREVIOUS cabinet's marks looking current --
                # my own fix's hole, caught by the test for it. Cleared,
                # they are re-taken from the new cabinet's own reading.
                conn.execute(
                    "UPDATE segment_state SET games_at_boundary = NULL, "
                    "coin_in_at_boundary = NULL, "
                    "coin_out_at_boundary = NULL WHERE id = 1")
            _stamp_baseline_epoch(conn)
            if previous and not same_machine:
                return ["the meters belong to a different machine epoch "
                        "than the last check's baseline -- a gateway swap "
                        "or a RAM clear. Re-baselined, and NOTHING "
                        "inferred: a delta across that boundary is another "
                        "cabinet's lifetime, not money that moved."]
            return []

        said: list[str] = []
        since = _meters_at_last_check_at(conn)
        for movement, meter_now in sorted(current.items()):
            was = previous.get(movement)
            if not isinstance(was, int):
                continue
            moved = meter_now - was
            if moved <= 0:
                # A meter going BACKWARDS is a RAM clear or a rollover,
                # not a negative movement. The poller's own decrease
                # detection owns that; inventing a movement from it would
                # book money that never moved.
                continue
            unpriced = _unpriced_since(conn, movement, since)
            if unpriced:
                # AN EVENT ROW EXISTS AND ITS AMOUNT IS UNKNOWN, so this
                # net cannot tell how much of the meter movement that row
                # already explains -- and anything it infers here is a
                # SECOND row for money that moved once. It stands down and
                # says so, which is the operator's rule applied to a
                # ledger: *"i prefer false refusal than falsely accepting
                # an outcome unknown"*. A missed event is a row late; a
                # double row is money that never moved.
                said.append(
                    f"net stood down on {movement}: the meter moved "
                    f"{moved} credits and {unpriced} row(s) in this window "
                    f"carry no amount, so how much they explain is not "
                    f"known. No meter_delta row -- a second row for one "
                    f"movement is worse than a late one. This clears when "
                    f"the movement's amount is known (LAB-PENDING 43).")
                continue
            ledgered = _ledgered_since(conn, movement, since)
            residual = moved - ledgered
            if residual < MIN_RESIDUAL_CREDITS:
                continue
            row = record_movement(
                conn, movement=movement, amount_cents=None,
                occurred_at=now or utc_now(), values=values,
                origin=ORIGIN_METER_DELTA, now=now)
            if row is not None:
                said.append(
                    f"ledger short by {residual} credits on {movement}: the "
                    f"meter moved {moved} and {ledgered} was ledgered since "
                    f"the last check, so an event was missed. Recorded as "
                    f"{ORIGIN_METER_DELTA} -- the amount is the meter's and "
                    f"exact, the time only as fine as this sweep.")
        conn.execute(
            "UPDATE segment_state SET meters_at_check = ?, "
            "meters_at_check_at = ? WHERE id = 1",
            (json.dumps(current, sort_keys=True), now or utc_now()))
        return said
    except Exception as exc:                                    # noqa: BLE001
        return [f"WARNING: ledger reconciliation failed "
                f"({type(exc).__name__}: {exc}); the poll loop continues"]


def _meters_at_last_check_at(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT meters_at_check_at FROM segment_state WHERE id = 1").fetchone()
    return None if row is None else row[0]


def current_epoch(conn: sqlite3.Connection) -> int | None:
    """The machine epoch this gateway is in now, or None. A local SELECT.

    WHY THIS EXISTS, found by Fable running their reader on real rows
    (2026-12-04): none of the five `record_movement` call sites in the
    poller passes an `epoch_id`, because `state` is not in scope at any of
    them -- they are called from ticket, handpay, bill and AFT handlers
    several frames below the cycle. So every ledger row, and the `open`
    row a money-in writes, was stored attached to NO epoch. Their reader
    papered over it from `ingest.epoch_id`, which the server resolves; the
    gateway's own record -- the witness of last resort -- had the hole.

    Threading `state` through five call chains would have fixed the five
    and missed the sixth the next time somebody added one. The epoch is
    MACHINE-LEVEL state the gateway already owns, so the fix belongs here:
    `machine_epochs` defines the current epoch as the row that has not
    ended, and `meters_current` carries what the last cycle stamped as a
    second source. No poll, no new argument, and a caller that DOES know
    its epoch still overrides it.
    """
    for sql in (
            "SELECT id FROM machine_epochs WHERE ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            "SELECT epoch_id FROM meters_current WHERE id = 1"):
        try:
            row = conn.execute(sql).fetchone()
        except sqlite3.Error:
            continue
        if row is not None and row[0] is not None:
            return int(row[0])
    return None


def accounting_denomination(conn: sqlite3.Connection) -> int | None:
    """Cents per accounting credit, from LP 0x1F, or None.

    None is a real answer and never a 1: a cabinet whose denomination has
    not been read is not a one-cent cabinet, and treating it as one would
    make a 25c machine's money look like small change. Every caller here
    has to say what it does without this number.

    AND NEVER ANOTHER CABINET'S. `interrogations` has carried `epoch_id`
    since epochs existed and this function read straight past it --
    MEASURED 2026-12-03: after a swap, 247's 25c accounting denomination
    was still being returned as 244's, because 244 had answered no LP
    0x1F (§4.4 lets a machine ignore a long poll it does not support) and
    the newest non-NULL row in the table was the old cabinet's.
    Everything downstream converts credits to money with this number --
    the 49-cent close threshold, the idle timer's choice, and the
    reconciliation net's credits-against-cents comparison -- so a stale
    one does not fail, it silently prices a 1c cabinet's credits at 25c.
    The docstring above already said the rule; the query did not
    implement it.

    A row whose epoch is NULL is still accepted: that is a database from
    before the column, not evidence of a swap. Only a KNOWN different
    epoch is refused -- and the NEWEST row that has a denomination is the
    one judged, never a filter that reaches past it to an older one.
    """
    try:
        row = conn.execute(
            "SELECT accounting_denomination, epoch_id FROM interrogations "
            "WHERE accounting_denomination IS NOT NULL "
            "ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        # The same reasoning as `latest_credit`: a table without the
        # column is an ABSENCE of epoch information, not a swap, and
        # returning None here instead would make a 25c cabinet's money
        # unpriceable on any gateway the migration has not reached.
        try:
            row = conn.execute(
                "SELECT accounting_denomination, NULL FROM interrogations "
                "WHERE accounting_denomination IS NOT NULL "
                "ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.Error:
            return None
    if row is None or row[0] is None:
        return None
    live = current_epoch(conn)
    if row[1] is not None and live is not None and int(row[1]) != live:
        return None
    value = int(row[0])
    return value if value > 0 else None


def _ledgered_since(conn: sqlite3.Connection, movement: str,
                    since: str | None) -> int:
    """Credits of this movement already ledgered since `since`.

    In CREDITS, because the meters are, and the ledger stores cents. The
    accounting denomination converts; without it the comparison cannot be
    made and this returns 0, which makes every movement look unledgered
    -- so the caller must not reconcile at all in that case. See
    `reconcile_ready`.
    """
    denom = accounting_denomination(conn)
    if not denom:
        return 0
    total = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM money_events "
        "WHERE movement = ? AND amount_cents IS NOT NULL "
        "AND occurred_at > COALESCE(?, '')", (movement, since)).fetchone()
    return int(total[0] // denom) if total else 0


def _unpriced_since(conn: sqlite3.Connection, movement: str,
                    since: str | None) -> int:
    """Rows of this movement in the window whose AMOUNT is unknown.

    THIS IS WHY THE NET USED TO DOUBLE-RECORD EVERY BILL. The 0x4F event
    path writes `amount_cents` NULL, because the face value behind a
    denomination code is not known on this floor yet (LAB-PENDING 43).
    `_ledgered_since` sums only non-NULL amounts, so a bill the event
    path had ALREADY ledgered contributed zero, the net saw the whole
    meter movement as unexplained, and a second `meter_delta` row went in
    beside the first.

    Fable found it on 2026-12-04 and read it as an ordering race -- the
    sweep seeing a bill before its event -- and therefore rare, since
    0x4F normally comes first. **It is not a race.** Reproduced
    2026-12-05 in the OTHER order too: event first, sweep second, two
    rows. Every bill, every cabinet, in either order, with sessions now on
    by default on both gateways.
    """
    row = conn.execute(
        "SELECT COUNT(*) FROM money_events "
        "WHERE movement = ? AND amount_cents IS NULL "
        "AND occurred_at > COALESCE(?, '')", (movement, since)).fetchone()
    return int(row[0]) if row else 0


def reconcile_ready(conn: sqlite3.Connection) -> bool:
    """Is the comparison meaningful at all?

    It needs the accounting denomination, because the meters are in
    accounting credits and the ledger is in cents. Without it every
    movement would appear unledgered and this would manufacture a
    meter_delta row for every real event -- turning the net into a source
    of false money. So: no denomination, no reconciliation.
    """
    return bool(accounting_denomination(conn))
