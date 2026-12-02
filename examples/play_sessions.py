#!/usr/bin/env python3
"""Play sessions and a money ledger, both write-once, both drained.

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
import datetime
import sqlite3
import time

# --- what a snapshot is ------------------------------------------------------

# Filled by install_schema() from the poller's own column list, so this
# module can never drift from the table it copies.
C7_SNAPSHOT_FIELDS: tuple[str, ...] = ()

# `kind` on a session row. A session is the rows sharing a session_seq;
# `session_seq` is the GROUPING key and must never carry a unique index --
# a session has many rows, and a card can go out and come back in.
SESSION_KINDS = ("open", "close", "card_in", "card_out", "split")

# `movement` on a ledger row. The operator was explicit about the last
# two: "Aft in and out are money move."
MONEY_MOVEMENTS = ("bill_in", "ticket_in", "ticket_out", "handpay",
                   "jackpot", "aft_in", "aft_out")

# Where a snapshot came from. Never a guess: a boundary that no poll could
# answer is UNAVAILABLE with every meter NULL, which is the operator's own
# rule -- "i prefer false refusal than falsely accepting an outcome
# unknown" -- applied to a meter read.
SOURCE_C7 = "c7"
SOURCE_UNAVAILABLE = "unavailable"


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
    session_seq INTEGER NOT NULL,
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
    -- Whatever identifies the movement in its own table: a validation
    -- number, an AFT transaction id, a handpay row id. Free text because
    -- the five source tables have five shapes.
    reference TEXT,
    -- Which of the five existing tables, or which exception, this row was
    -- derived from -- so the ledger never becomes an unexplained second
    -- opinion about money.
    origin TEXT,
    meters_id INTEGER,
    meters_source TEXT NOT NULL,
    meters_polled_at TEXT,
    credit INTEGER,
    synced_at TEXT,
    {snap}
);
CREATE INDEX IF NOT EXISTS ix_money_undrained
    ON money_events (id) WHERE synced_at IS NULL;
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

-- The session number counter. Separate from the state row so that a
-- session number is never reused after a state row is cleared.
CREATE TABLE IF NOT EXISTS session_counter (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_seq INTEGER NOT NULL
);
"""


def install_schema(conn: sqlite3.Connection, c7_fields) -> None:
    """Create the tables and remember the snapshot column list."""
    global C7_SNAPSHOT_FIELDS
    fields = tuple(f for f in c7_fields if f.startswith("c7_"))
    if not fields:
        raise ValueError("no c7_ columns given: refusing to build a "
                         "session table with no snapshot")
    C7_SNAPSHOT_FIELDS = fields
    conn.executescript(schema(fields))
    conn.execute("INSERT OR IGNORE INTO session_counter (id, next_seq) "
                 "VALUES (1, 1)")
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
    if not C7_SNAPSHOT_FIELDS:
        raise RuntimeError("install_schema() has not run: no snapshot "
                           "columns are known")
    cols = ", ".join(C7_SNAPSHOT_FIELDS)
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
    polled_at, values = row[0], dict(zip(C7_SNAPSHOT_FIELDS, row[1:]))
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
    if not C7_SNAPSHOT_FIELDS:
        raise RuntimeError("install_schema() has not run")
    taken = {f: values.get(f) for f in C7_SNAPSHOT_FIELDS}
    if all(v is None for v in taken.values()):
        return Snapshot({}, SOURCE_UNAVAILABLE, polled_at)
    return Snapshot(taken, source, polled_at)


def _snapshot_binds(snap: Snapshot) -> tuple[list[str], list]:
    cols = list(C7_SNAPSHOT_FIELDS)
    return cols, [snap.values.get(c) for c in cols]


# --- writing rows ------------------------------------------------------------

def write_session_event(conn: sqlite3.Connection, *, session_seq: int,
                        kind: str, occurred_at: str, snap: Snapshot,
                        epoch_id: int | None = None,
                        credit: int | None = None,
                        card_number: str | None = None,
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
    cols, binds = _snapshot_binds(snap)
    fixed = ["session_seq", "kind", "occurred_at", "recorded_at", "epoch_id",
             "meters_id", "meters_source", "meters_polled_at", "credit",
             "card_number", "rule", "params_version", "spans_gap_seconds",
             "epochs_spanned"]
    names = fixed + cols
    marks = ", ".join("?" for _ in names)
    cur = conn.execute(
        f"INSERT INTO play_session_events ({', '.join(names)}) "
        f"VALUES ({marks})",
        [session_seq, kind, occurred_at, now or utc_now(), epoch_id,
         snap.meters_id, snap.source, snap.polled_at, credit, card_number,
         rule, params_version, spans_gap_seconds, epochs_spanned] + binds)
    return int(cur.lastrowid)


def write_money_event(conn: sqlite3.Connection, *, movement: str,
                      occurred_at: str, snap: Snapshot,
                      amount_cents: int | None = None,
                      epoch_id: int | None = None,
                      session_seq: int | None = None,
                      reference: str | None = None,
                      origin: str | None = None,
                      credit: int | None = None,
                      now: str | None = None) -> int:
    """Insert ONE immutable ledger row. Returns its id."""
    if movement not in MONEY_MOVEMENTS:
        raise ValueError(f"not a money movement: {movement!r}")
    cols, binds = _snapshot_binds(snap)
    fixed = ["movement", "amount_cents", "occurred_at", "recorded_at",
             "epoch_id", "session_seq", "reference", "origin", "meters_id",
             "meters_source", "meters_polled_at", "credit"]
    names = fixed + cols
    marks = ", ".join("?" for _ in names)
    cur = conn.execute(
        f"INSERT INTO money_events ({', '.join(names)}) VALUES ({marks})",
        [movement, amount_cents, occurred_at, now or utc_now(), epoch_id,
         session_seq, reference, origin, snap.meters_id, snap.source,
         snap.polled_at, credit] + binds)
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
    # Threshold_Out: the credit level that chooses between the two above.
    threshold_out_credits: int = 0
    # S-12, the parked-machine backstop. Kept SEPARATE rather than folded
    # into the two above because the spec numbers them separately and
    # their intended precedence is not stated anywhere this side can
    # read. So the code takes whichever applicable timer is SHORTEST and
    # records which rule fired -- the precedence is configuration, not a
    # guess compiled in. Raised with the operator.
    parked_timer_s: float = 3600.0
    # S-17/S-16. Credits below which an "open" is not worth a session.
    # Zero means any credit at all opens one, which is S-16 as written.
    open_threshold_credits: int = 0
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


# --- the rules ---------------------------------------------------------------

def open_session(conn: sqlite3.Connection, *, snap: Snapshot,
                 occurred_at: str, credit: int | None,
                 params: SessionParams, rule: str,
                 epoch_id: int | None = None,
                 card_number: str | None = None,
                 mono: float | None = None,
                 now: str | None = None) -> Live:
    """Open a session and write its `open` row. Returns the live state."""
    live = read_live(conn)
    if live.open:
        return live
    mono = time.monotonic() if mono is None else mono
    seq = _take_seq(conn)
    event_id = write_session_event(
        conn, session_seq=seq, kind="open", occurred_at=occurred_at,
        snap=snap, epoch_id=epoch_id, credit=credit,
        card_number=card_number, rule=rule,
        params_version=params.version, now=now)
    live = Live(session_seq=seq, opened_at=occurred_at,
                open_event_id=event_id, card_number=card_number,
                card_in_at=occurred_at if card_number else None,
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
        occurred_at=occurred_at, snap=snap, epoch_id=epoch_id,
        credit=credit, card_number=live.card_number, rule=rule,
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
    if not live.open:
        # S-10: a card event does not itself open a session. A session
        # opens on credit (S-16). A card in an idle machine is a card in
        # an idle machine.
        return None
    event_id = write_session_event(
        conn, session_seq=live.session_seq,
        kind="card_in" if inserted else "card_out",
        occurred_at=occurred_at, snap=snap, epoch_id=epoch_id,
        credit=credit, card_number=card_number,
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
        occurred_at=occurred_at, snap=snap, epoch_id=epoch_id,
        credit=credit, card_number=live.card_number, rule="S-09",
        params_version=live.params_version,
        spans_gap_seconds=live.gap_seconds, now=now)


def evaluate(conn: sqlite3.Connection, *, snap: Snapshot, credit: int | None,
             params: SessionParams, occurred_at: str,
             epoch_id: int | None = None, mono: float | None = None,
             identity_changed: bool = False,
             gap_seconds: float = 0.0,
             now: str | None = None) -> list[str]:
    """One cycle's worth of session rules. Returns what it did, for logging.

    Called from the poller's cycle with the reading it ALREADY has. Polls
    nothing. Writes at most one session row per call.

    The card-absent rules, all implementable with no reader because S-17
    says so -- "'Unknown' is a real session from its first credit,
    governed by the same card-absent rules... as any carded session with
    the card out":

      S-16  open on first credit
      S-01  credit reaches zero -> close
      S-02  Timer_Out / Timer_Out_High, chosen by Threshold_Out
      S-12  parked machine: credit sitting unplayed -> close anyway
      A3    the machine identity changed -> close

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
        return did

    if not live.open:
        if credit > params.open_threshold_credits:
            open_session(conn, snap=snap, occurred_at=occurred_at,
                         credit=credit, params=params, rule="S-16",
                         epoch_id=epoch_id, mono=mono, now=now)
            did.append(f"session opened on first credit ({credit})")
        return did

    played = live.last_credit is not None and credit != live.last_credit
    if played:
        live.last_activity_mono = mono

    if credit <= 0:
        # S-01. Credit reaching zero closes the session at once -- there
        # is nothing left to play with and nothing to attribute.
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
    high = credit > params.threshold_out_credits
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
                      f"with {credit} credits on it ({rule})"]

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
    """
    try:
        row = conn.execute(
            "SELECT credits FROM credit_samples ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return None if row is None or row[0] is None else int(row[0])


def on_cycle(conn: sqlite3.Connection, *, values: dict, now: str,
             params: SessionParams, epoch_id: int | None = None,
             identity_changed: bool = False,
             gap_seconds: float = 0.0,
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
        snap = snapshot_from_values(values, now)
        if credit is None:
            credit = latest_credit(conn)
        return evaluate(conn, snap=snap, credit=credit, params=params,
                        occurred_at=now, epoch_id=epoch_id, mono=mono,
                        identity_changed=identity_changed,
                        gap_seconds=gap_seconds, now=now)
    except Exception as exc:                                    # noqa: BLE001
        return [f"WARNING: session bookkeeping failed "
                f"({type(exc).__name__}: {exc}); the poll loop continues "
                f"and no session row was written this cycle"]
