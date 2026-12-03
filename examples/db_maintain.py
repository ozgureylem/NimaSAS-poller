#!/usr/bin/env python3
"""Keep the gateway database from growing: scheduled, and safe beside a
running poller.

    python3 examples/db_maintain.py status  --db gateway.sqlite3
    python3 examples/db_maintain.py run     --db gateway.sqlite3
    python3 examples/db_maintain.py enable-auto-vacuum --db gateway.sqlite3

WHY THIS IS NOT A CRON LINE SAYING `VACUUM`.

VACUUM rewrites the whole file. While it does, nothing else can write --
and the poller has ten seconds to answer a cashout (SAS 6.02 §15.7) before
the machine gives up and locks into a handpay. MEASURED ON THE LAB PI,
2026-11-19: 34.6 SECONDS for a 103.6 MB database, 3.5x that window. It was
an estimate here until then. A nightly VACUUM
is therefore a nightly window in which a cashout becomes a handpay, and an
event queue that nobody is draining. It also needs free disk about equal
to the database (spec §6.5), so it cannot rescue a disk that is filling.

What a running gateway can afford is INCREMENTAL vacuum: SQLite hands back
a few hundred free pages per call, each call a transaction of a few
milliseconds, and the poller writes between them. That needs the database
to be in `auto_vacuum = INCREMENTAL` mode, which spec §6.1 asks for "from
the first creation of the database" and which no database made so far has.
Turning it on afterwards takes exactly one full VACUUM -- so that one is a
separate, deliberate command, run with the poller stopped, and it checks
that it is.

So:

  enable-auto-vacuum   ONCE per database, poller and gateway client
                       STOPPED. The only full VACUUM in this tool.
  run                  the scheduled one. Never blocks for long. Safe
                       beside a running poller.
  status               read-only.

AND VACUUM RECLAIMS ONLY WHAT HAS BEEN DELETED. A database nothing is ever
deleted from has no free pages, and vacuuming it achieves nothing however
often it runs. Two things delete here:

  * the meter-history ring (`--mode ring`) evicts its oldest rows by
    itself. `--mode append` never deletes anything, by design;
  * `run --prune-acked-hours 48` deletes drained rows the SERVER has
    acknowledged, 48 hours after the acknowledgement (spec §6.4). It is
    OFF unless asked for, because on a lab gateway the analysis tools read
    this same database and a pruned event is gone from it.

Pruning follows §6.4 to the letter: "Prune on confirmed ACK, never on a
timer." A row with no `synced_at` is NEVER deleted, however old -- it is
reported instead, because an undelivered row past 48 hours is a fault to
look at, not space to reclaim.

`validation_pool`, the meter tables and anything without a `synced_at`
column are never touched.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from examples.sql_poll_logger import open_gateway_db, utc_now  # noqa: E402

# How far past its retention a row may sit before the run says so. 13 hours,
# and the number is derived, not chosen: the timer fires every 12 hours, so a
# row still here 13 hours past its window means AT LEAST ONE SCHEDULED RUN
# DID NOT TAKE IT. The extra hour covers the timer's RandomizedDelaySec
# (10 min) and a run that stops at its 120 s ceiling.
#
# THIS IS NOW THE ONLY AGE WARNING. Spec §6.4 / §15 also asks for an
# "Unacknowledged-event alert 48 h", and this tool carried one until
# 2026-11-18, when the operator removed it: both thresholds answer the single
# question "why is this row still on my disk?", and one answer is easier to
# act on than two. MIGRATION-SPEC-AMENDMENTS A48 records the divergence and
# what it costs, which is not nothing -- an undrained row in a 30-day table
# is now reported at 733 h rather than at 48.
#
# §6.4's other half is untouched: an unacknowledged row is still NEVER
# deleted, whatever its age. Only the reporting changed.
RETENTION_OVERDUE_GRACE_HOURS = 13.0
# How much one transaction may do. Small on purpose: every one of these
# holds the write lock the poller needs, and the poller is on a clock.
PRUNE_BATCH_ROWS = 500
VACUUM_STEP_PAGES = 200
# HOW MUCH ONE RUN RECLAIMS, and the gap before the next. Operator's spec,
# 2026-11-28: "I want maintenance reclaims <=25 MB per run, 23 s gap, repeat
# until under 5 MB."
#
# WHY A SIZE BUDGET AND NOT ONLY --max-seconds. The time budget makes a run's
# work unpredictable: the 2026-11-26 run spent its whole 120 s pruning
# 522,500 rows and reclaimed 0.0 MB, while others returned 7.9. A size cap
# makes each run a known quantity of I/O, so the gap between runs is a known
# share of the poller's time rather than whatever is left over.
#
# THE NUMBERS, against the operator's own 186.9 MB of reclaimable pages:
# 25 MB a run clears it in about 7.5 runs, so roughly 7.5 x 23 s = under
# three minutes of gaps -- one maintenance window instead of the 3.7 MB a
# day it had been managing. 23 is prime, like every other interval on this
# gateway, so the gaps do not beat against the sweeps.
VACUUM_MAX_BYTES_PER_RUN = 25 * 1_000_000
PAUSE_S = 0.05
# A scheduled run stops here even with work left. Tomorrow's run continues;
# a job that runs until it is finished is a job that can run for an hour.
DEFAULT_MAX_SECONDS = 120.0
# §6.5 item 3: "VACUUM needs free space roughly equal to the database size."
VACUUM_FREE_SPACE_FACTOR = 1.2
AUTO_VACUUM_MODES = {0: "NONE", 1: "FULL", 2: "INCREMENTAL"}
# §6.2: the meter ring is local diagnostic state and is never drained, so it
# has no synced_at and is never a candidate. Named anyway, so that a column
# added to it tomorrow cannot make it one.
NEVER_PRUNED = frozenset({
    # One row, replaced in place every cycle, in both modes. Nothing to
    # prune, and the baseline a restart uses to recognise a RAM clear.
    "meters_current",
    # meters_history WAS HERE, as a gate rather than a description, waiting
    # for the operator. REMOVED 2026-11-18 on his decision: "for meters, yes
    # add synced_at. I will want to keep them for 72 hours as well (after
    # sync)." The column was already there and the drain was already
    # hardware-proven -- "meters_history drained? True, meters_current
    # refused? True", nine tables draining -- so this entry was the only
    # thing left, and removing a pruning guard is a decision about deleting
    # data that AGENT-BOARD.md reserves for him.
    #
    # The 72 hours it now gets is in RETENTION_HOURS below and was written
    # at the same time as machine_events', so nothing else changed.
    #
    # WHAT IS STILL OWED, named by the comment this replaces: "a soak long
    # enough to show the server really has what the gateway is about to
    # drop." The server in the lab is a laptop. A row dropped here 72 hours
    # after that laptop acknowledged it exists ONLY on the laptop, so a
    # wiped or un-backed-up laptop loses meter history permanently. The
    # gateway is the backup of last resort, and this is the change that
    # makes it stop being one for meters.
    # pool_fills and host_requests LEFT on the operator's decision,
    # 2026-11-18: both now carry a synced_at, drain, and are pruned on the
    # 720-hour default like every other drained table.
    #
    # validation_pool STAYS. He asked for it too, and it is the one I have
    # not done: it has no `id`, so neither the drain nor the pruner can
    # address a row, and it holds the numbers tickets are printed with. A
    # 720-hour window would delete numbers the server issued and still
    # believes this gateway holds -- including AVAILABLE ones on a quiet
    # cabinet -- which costs ticket-printing capacity and leaves nobody able
    # to say where they went. The table is a few hundred rows; there is
    # nothing to reclaim. See MANUAL.md and A49.
    "validation_pool", "counters",
    "validation_queries",
    # Which machine every other row belongs to. A gateway carried between
    # cabinets needs every epoch it ever recorded to place a late row.
    "machine_epochs"})

# THE RETENTION SPEC, decided by the operator on 2026-11-15 (AGENT-BOARD,
# "DECIDED -- the retention spec"). Hours a row is kept AFTER the server
# acknowledged it.
#
# WRITTEN AS "72 HOURS IS THE EXCEPTION". One table is big -- machine_events
# at roughly 39 MB a day -- and it is the only one named. So the short
# window is named for the table that needs it, and
# everything else, INCLUDING A TABLE ADDED TOMORROW, gets the long one. A
# retention policy should fail toward keeping things.
#
# These are a DISASTER-RECOVERY window, not a tidiness threshold: the
# gateway is the server's backup of last resort, so a server restored from
# a backup younger than the window can pull again what it lost.
#
# THE OTHER HALF OF THAT PROMISE IS NOW KEPT. This used to end "that needs
# a 'replay since T' command which does not exist yet ... the window is a
# promise the drain cannot keep." It exists: gateway/client.py's
# apply_replay(), reached through the invite payload, puts acknowledged
# rows back in the drain and is applied BEFORE that exchange collects its
# events, so recovered rows ride the same batch.
#
# It is BY ROW ID, not by time, which is why the stale wording was wrong
# in its shape and not only in its tense -- "since T" is the thing that
# cannot be built correctly here. Event ids are arrival order within one
# collection path, and a slower path files an older event under a newer
# id, so a cut by time re-sends some rows twice and misses others. The
# server names the last id it holds per table and everything above it
# drains again.
#
# So the number below is a real budget now: it is how old a server backup
# may be and still be made whole from the floor. Shortening it to save
# disk shortens that.
# meters_history MOVED OUT on 2026-11-19, operator's decision: "pruning
# after 720 hours, warning after 733 ... i meant meter history". Its 72
# hours were inherited from the years it sat inert in NEVER_PRUNED, never
# chosen for a table that drains. Meter history is disaster-recovery
# material like everything else, so it takes the long window by falling
# through to DEFAULT_RETENTION_HOURS rather than being named here.
#
# WHAT THAT COSTS, and it is the whole of the trade: on the lab soak,
# 72 hours held about 27,000 rows; 720 hours holds roughly 269,000, near
# 264 MB at the measured ~982 bytes a row. The file plateaus an order of
# magnitude higher -- about 25 MB of meter history becomes about 264 MB --
# so --db-size-warning-mb stops being a formality and becomes the guard
# that matters. Raised from 500 to 750 on the soak unit, 2026-11-19, with
# the plateau computed at roughly 275 MB -- see A50 and A51.
RETENTION_HOURS = {"machine_events": 72.0}
DEFAULT_RETENTION_HOURS = 30 * 24.0


def retention_hours(table: str) -> float:
    return RETENTION_HOURS.get(table, DEFAULT_RETENTION_HOURS)


# What to look for in /proc to decide whether something is still writing.
WRITER_MARKERS = ("sql_poll_logger", "gateway.client", "gateway/client.py")


def log(message: str) -> None:
    print(f"[{utc_now()}] {message}", flush=True)


def mb(n: int) -> str:
    return f"{n / (1024 * 1024):.1f} MB"


# --- reading the database's own state ----------------------------------------

def file_sizes(path: str) -> dict:
    out = {}
    for suffix in ("", "-wal", "-shm"):
        try:
            out[suffix or "db"] = os.path.getsize(path + suffix)
        except OSError:
            out[suffix or "db"] = 0
    return out


def page_facts(conn: sqlite3.Connection) -> dict:
    get = lambda name: conn.execute(f"PRAGMA {name}").fetchone()[0]   # noqa: E731
    return {"page_size": get("page_size"), "page_count": get("page_count"),
            "freelist_count": get("freelist_count"),
            "auto_vacuum": get("auto_vacuum"),
            "journal_mode": str(get("journal_mode")).lower()}


def prunable_tables(conn: sqlite3.Connection) -> list[str]:
    """Tables with BOTH an `id` and a `synced_at`, minus the ones that are
    never a candidate. Read from the database, not from a list here, so a
    drained table the poller gains tomorrow is covered -- and guarded by
    NEVER_PRUNED, so one it must keep cannot become covered by accident."""
    found = []
    for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"):
        if name in NEVER_PRUNED or name.startswith("sqlite_"):
            continue
        cols = {row[1] for row in conn.execute(f'PRAGMA table_info("{name}")')}
        if {"id", "synced_at"} <= cols:
            found.append(name)
    return found


def _when_column(conn: sqlite3.Connection, table: str) -> str | None:
    """The column that says when a row was recorded. Every drained table
    has one and no two agree on its name."""
    cols = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
    for preferred in ("occurred_at", "captured_at", "started_at", "at",
                      "polled_at", "recorded_at"):
        if preferred in cols:
            return preferred
    for col in cols:
        if col.endswith("_at") and col != "synced_at":
            return col
    return None


# --- pruning (§6.4) ----------------------------------------------------------

# How fresh the credit figure must be for --require-zero-credits to trust
# it. The poller writes credit_samples every few cycles; two minutes is
# several of those, so a reading older than this means the poller is not
# writing and the gate cannot be evaluated.
CREDIT_MAX_AGE_S = 120.0

# OPERATOR'S MAINTENANCE SPEC, 2026-11-28, in his words:
#
#   "maintenance will be automatically triggered every 12 hours. First check
#   if there's credit on the machine or not. If there's credit, then check if
#   the machine is out of service or not. if zero credit or out of service: do
#   the maintenance. otherwise defer. check deferred machine every 10 minutes
#   to get 0 zero credit or out of service. threshold for deferred run is 5MB
#   space to be recovered. if less, we can wait until the next scheduled
#   maintenance (12 hours). even the machine was out of service or had 0
#   credits; any rte event such as attendant menu entered, ticket inserted,
#   bill accepted, etc will defer the maintenance for 10 minutes"
#
# Any machine event within this window defers the run, EVEN WHEN THE GATE IS
# OPEN. Ten minutes, per the spec.
#
# THIS IS SAFE TO CHECK AS "ANY EVENT AT ALL", measured rather than assumed.
# The concern was exception 0x01 -- the machine echoing its own address under
# RTE framing (HANDOVER §3.7), 217,595 rows in the lab database, more than
# game starts and ends combined. If that arrived on every idle poll, "any
# event" would be permanently true and nothing would ever be maintained.
#
# It does not. Over the 15.5 hours of 2026-11-26T23:30 to 2026-11-27T15:00,
# with the cabinet parked on 500.00 restricted and nobody touching it, the
# event table recorded **nothing at all**. Not one row. So 0x01 tracks play
# (about 2.9 per game start), the background set is empty, and the spec's
# "any rte event" is exactly implementable as written.
ACTIVITY_QUIET_S = 600.0
# The attendant-menu bracket that reports reserve. A54: 0x86 is not an edge
# but a STATE REPORT issued at menu exit, so the state is whatever the last
# bracket said -- 130 then 134 then 131 is reserved, 130 then 131 is not.
MENU_ENTERED, MENU_EXITED, OUT_OF_SERVICE = 130, 131, 134


def current_credits(conn: sqlite3.Connection, *,
                    now: str | None = None) -> tuple[int | None, float | None]:
    """(credits, how many seconds old that figure is), or (None, None).

    THE SAME SOURCE, IN THE SAME ORDER, AS THE HEARTBEAT'S `credit_meter`
    (gateway/client.py build_heartbeat): newest credit_samples row, else
    meters_current. The gate has to agree with the number the operator and
    the server are looking at, or a deferred run cannot be explained.

    None means this database cannot say -- no sample and no meter row. That
    is not the same as zero and must never be treated as it.

    AND IT MUST BE THIS CABINET'S FIGURE (2026-12-06). A gateway keeps its
    database when it is moved to another cabinet, so the newest sample
    can be the previous machine's: an empty old cabinet would read as
    zero while a customer plays the new one, and this is the gate that
    lets maintenance start. Same rule as gateway/client.py
    `credits_on_this_machine` and the poller's `stamp_is_current`: judge
    the NEWEST reading, never filter past it to an older one, and refuse
    it only on a KNOWN change of epoch. A refused reading falls through
    to the next source; if none is this machine's, the answer is None.
    """
    now = now or utc_now()
    live = None
    for sql in ("SELECT id FROM machine_epochs WHERE ended_at IS NULL "
                "ORDER BY id DESC LIMIT 1",
                "SELECT epoch_id FROM meters_current WHERE id = 1"):
        try:
            found = conn.execute(sql).fetchone()
        except sqlite3.Error:
            continue
        if found is not None and found[0] is not None:
            live = int(found[0])
            break
    for with_epoch, plain in (
            ("SELECT credits, sampled_at, epoch_id FROM credit_samples "
             "ORDER BY id DESC LIMIT 1",
             "SELECT credits, sampled_at FROM credit_samples "
             "ORDER BY id DESC LIMIT 1"),
            ("SELECT c7_current_credits, polled_at, epoch_id "
             "FROM meters_current",
             "SELECT c7_current_credits, polled_at FROM meters_current"),
            ("SELECT sm_current_credits, polled_at, epoch_id "
             "FROM meters_current",
             "SELECT sm_current_credits, polled_at FROM meters_current")):
        try:
            row = conn.execute(with_epoch).fetchone()
        except sqlite3.Error:
            try:      # a database from before the epoch column
                row = conn.execute(plain).fetchone()
            except sqlite3.Error:
                continue
        if row is None or row[0] is None or row[1] is None:
            continue
        if (len(row) > 2 and row[2] is not None and live is not None
                and int(row[2]) != live):
            continue                    # a KNOWN other cabinet's figure
        age = conn.execute(
            "SELECT (julianday(?) - julianday(datetime(?))) * 86400.0",
            (now, row[1])).fetchone()[0]
        return int(row[0]), (None if age is None else float(age))
    return None, None


def out_of_service(conn: sqlite3.Connection) -> bool:
    """Is the cabinet in reserve (out of service by attendant)? A54.

    SAS 6.02 has no "back in service" exception, so this cannot be done by
    watching for an edge. What it does have, measured on hardware
    2026-11-27, is that exception 0x86 is re-issued on EVERY attendant-menu
    exit while the machine is out of service -- the operator entered the
    menu, changed nothing, came out, and 0x86 arrived again. So 0x86 is a
    STATE REPORT and the state is whatever the last menu bracket said:

        130 ... 134 ... 131   ->  reserved
        130 ......... 131     ->  enabled for play

    Corroborated in the same run: the one bracket with no 0x86 is the one
    followed seventeen seconds later by exception 140, a game being
    selected. The reading agrees with the machine becoming playable and not
    merely with somebody's recollection of which button they pressed.

    FALSE when it cannot be established. No bracket at all means a cabinet
    nobody has ever taken out of service through the menu, and an unproven
    "it is reserved" is the one answer that could let a vacuum run while a
    player is sitting there.
    """
    exited = conn.execute(
        "SELECT id FROM machine_events WHERE exception_code = ? "
        "ORDER BY id DESC LIMIT 1", (MENU_EXITED,)).fetchone()
    if exited is None:
        return False
    entered = conn.execute(
        "SELECT id FROM machine_events WHERE exception_code = ? AND id < ? "
        "ORDER BY id DESC LIMIT 1", (MENU_ENTERED, exited[0])).fetchone()
    if entered is None:
        return False
    return conn.execute(
        "SELECT 1 FROM machine_events WHERE exception_code = ? "
        "  AND id > ? AND id < ? LIMIT 1",
        (OUT_OF_SERVICE, entered[0], exited[0])).fetchone() is not None


def recent_activity(conn: sqlite3.Connection, *,
                    quiet_s: float = ACTIVITY_QUIET_S,
                    now: str | None = None) -> tuple[bool, str]:
    """(is the machine in use, what was seen). ACTIVITY_QUIET_S explains
    why "any event" is the right test on this cabinet.

    The spec applies this EVEN WHEN the credit or reserve gate is open: a
    machine at zero credits that somebody just put a ticket into is about
    to have credits, and a reserved machine whose attendant is still at the
    menu is about to be released.
    """
    now = now or utc_now()
    # BOUNDED AT BOTH ENDS, and the upper bound is not decoration.
    #
    # `occurred_at` is compared as TEXT, so anything that sorts above a
    # real ISO timestamp reads as "just now" -- and this check defers on
    # any hit, so a single malformed row would defer maintenance for ever.
    # Found by tests/test_gateway_link_e2e.py (not mirrored), whose
    # fixture stores the
    # literal 't': 't' > '2026-...' because 0x74 > 0x32. Same family as the
    # `datetime('now')` space-versus-T trap on the agent board.
    #
    # A minute of slack above `now` absorbs clock skew between the poller
    # writing a row and this reading it; anything further ahead is not a
    # timestamp this cabinet produced.
    row = conn.execute(
        "SELECT occurred_at, exception_code, description FROM machine_events "
        "WHERE occurred_at > strftime('%Y-%m-%dT%H:%M:%S', ?, ?) "
        "  AND occurred_at <= strftime('%Y-%m-%dT%H:%M:%S', ?, '+60 seconds') "
        "ORDER BY id DESC LIMIT 1",
        (now, f"-{int(quiet_s)} seconds", now)).fetchone()
    if row is None:
        return False, ""
    return True, (f"exception 0x{int(row[1]):02X} ({row[2]}) at {row[0]}")


def may_vacuum_now(conn: sqlite3.Connection, *, max_age_s: float = CREDIT_MAX_AGE_S,
                   now: str | None = None) -> tuple[bool, str]:
    """(go ahead, why not) for --require-zero-credits.

    WHY THE GATE EXISTS, because it is not about tidiness. If a customer
    asks to cash out while the write path is held, the host cannot answer
    inside the ten seconds §15.7 allows and THE MACHINE LOCKS INTO A
    HANDPAY -- the defect this gateway was built to remove. A refused
    ticket during the same window costs nothing by comparison. Credits on
    the machine are the precondition for a cashout, so zero credits is what
    removes the risk.

    A reading this cannot trust is a refusal, not a go-ahead. Deferring
    costs disk; proceeding on a guess costs a handpay.
    """
    credits, age = current_credits(conn, now=now)
    if credits is None:
        return False, ("this database has no credit figure to check (no "
                       "credit_samples row and no meters_current row)")
    if age is None or age > max_age_s:
        shown = "unknown" if age is None else f"{age:.0f}s"
        return False, (f"the newest credit figure is {shown} old, over the "
                       f"{max_age_s:.0f}s limit -- the poller is not writing, "
                       "so the machine's state cannot be established")
    if credits != 0:
        return False, (f"the machine holds {credits} credits (read {age:.0f}s "
                       "ago); a cashout during maintenance would become a "
                       "handpay")
    return True, ""


def _has_ever_drained(conn: sqlite3.Connection, tables) -> bool:
    """Has this gateway ever had a server link? Judged by evidence -- a row
    that was once acknowledged -- not by a flag.

    Without a link every row is undrained forever, BY DESIGN, so the
    undrained half of `retention_overdue` would fire on every run of every
    lab gateway. That is how a warning gets ignored. A gateway that has
    never drained anything is a commissioning state or a bench tool;
    --db-size-warning-mb is what speaks about its disk.
    """
    return any(conn.execute(
        f'SELECT 1 FROM "{t}" WHERE synced_at IS NOT NULL LIMIT 1').fetchone()
        for t in tables)


def retention_overdue(conn: sqlite3.Connection,
                      grace_hours: float = RETENTION_OVERDUE_GRACE_HOURS,
                      *, now: str | None = None) -> dict[str, dict[str, float]]:
    """Rows past their retention window that are still on the disk, per
    table, split by WHY they are still here.

        {"machine_events": {"unpruned": 14.2, "undrained_age": 86.0}}

    A table appears only if at least one applies. The split is not
    cosmetic: the two have different causes and different fixes, and one
    line that merged them would send somebody to the wrong one.

      unpruned        HOURS PAST ITS RETENTION. Acknowledged, window
                      expired, not deleted -- the pruner should have taken
                      it. Measured from synced_at, exactly as `prune_acked`
                      deletes, so it can never report a row the pruner
                      would rightly have left alone.

      undrained_age   THE ROW'S OWN AGE IN HOURS, and deliberately NOT an
                      overrun, because an unacknowledged row has no
                      retention to be past.

    THE RETENTION CLOCK STARTS AT THE SERVER'S ACKNOWLEDGEMENT (operator,
    2026-11-18), and that decides the shape of this function. The gateway
    is the server's backup of last resort, so it holds a row for 30 days
    from the moment the server took responsibility for it -- not from when
    the cabinet produced it. A row drained late is therefore kept longer
    than its own age, never shorter.

    So an undrained row is NOT "past retention": its retention HAS NOT
    STARTED. It is reported anyway, past the same age threshold, because it
    occupies the disk exactly like any other row and nothing will reclaim
    it until the server takes it -- but it is reported as an age and named
    as a DRAIN fault, never as a pruner fault or a retention breach.

    `datetime()` on both sides throughout, for the reason `prune_acked`
    spells out: synced_at carries a 'T' and an offset, SQLite's datetime()
    does not, and a raw string compare is lexicographic.
    """
    now = now or utc_now()
    tables = prunable_tables(conn)
    linked = _has_ever_drained(conn, tables)
    out: dict[str, dict[str, float]] = {}
    for table in tables:
        keep = retention_hours(table)
        cutoff = keep + float(grace_hours)
        found: dict[str, float] = {}

        row = conn.execute(
            f'SELECT (julianday(?) - julianday(MIN(datetime(synced_at)))) * 24.0 '
            f'FROM "{table}" WHERE synced_at IS NOT NULL AND '
            f'datetime(synced_at) <= datetime(?, ?)',
            (now, now, f"-{cutoff} hours")).fetchone()
        if row and row[0] is not None:
            found["unpruned"] = float(row[0]) - keep

        when = _when_column(conn, table)
        if linked and when is not None:
            row = conn.execute(
                f'SELECT (julianday(?) - julianday(MIN(datetime("{when}")))) '
                f'* 24.0 FROM "{table}" WHERE synced_at IS NULL AND '
                f'"{when}" IS NOT NULL AND datetime("{when}") <= datetime(?, ?)',
                (now, now, f"-{cutoff} hours")).fetchone()
            if row and row[0] is not None:
                found["undrained_age"] = float(row[0])

        if found:
            out[table] = found
    return out


def prune_acked(conn: sqlite3.Connection, hours: float | None = None, *,
                now: str | None = None,
                deadline: float | None = None, batch: int = PRUNE_BATCH_ROWS,
                pause: float = PAUSE_S, clock=time.monotonic,
                sleep=time.sleep) -> dict[str, int]:
    """Delete rows the server acknowledged longer ago than their table's
    retention (`retention_hours`), or than `hours` for every table when
    one is given.

    ACKNOWLEDGED AND OLD, both, and "old" is measured from the
    ACKNOWLEDGEMENT, not from when the row was recorded. A row drained
    late is therefore kept longer than its window, never shorter -- the
    safe direction for something that exists as the server's backup.
    A row with synced_at NULL is not matched by any statement here.

    datetime() ON BOTH SIDES. synced_at is written by isoformat() and
    carries a 'T' and '+00:00'; SQLite's datetime() returns a space and no
    offset. Comparing the raw string is a lexicographic comparison in which
    'T' beats a space, and this repository has already found one "24-hour"
    window that was 48 hours wide because of it. Here the same mistake
    would delete rows up to a day early.

    In batches, each its own transaction, with a pause between: the poller
    needs the write lock this takes.
    """
    now = now or utc_now()
    deleted: dict[str, int] = {}
    for table in prunable_tables(conn):
        total = 0
        keep = retention_hours(table) if hours is None else float(hours)
        while deadline is None or clock() < deadline:
            done = conn.execute(
                f'DELETE FROM "{table}" WHERE id IN (SELECT id FROM "{table}" '
                f"WHERE synced_at IS NOT NULL AND datetime(synced_at) <= "
                f"datetime(?, ?) ORDER BY id LIMIT ?)",
                (now, f"-{keep} hours", int(batch))).rowcount
            conn.commit()
            total += done
            if done < batch:
                break
            sleep(pause)
        if total:
            deleted[table] = total
    return deleted


# --- space -------------------------------------------------------------------

def incremental_vacuum(conn: sqlite3.Connection, *, deadline: float | None = None,
                       step_pages: int = VACUUM_STEP_PAGES, pause: float = PAUSE_S,
                       max_bytes: int | None = VACUUM_MAX_BYTES_PER_RUN,
                       clock=time.monotonic, sleep=time.sleep) -> int:
    """Return free pages to the filesystem a step at a time. Returns how
    many pages went back. Does nothing, and says nothing, unless the
    database is in INCREMENTAL mode -- the caller reports that.

    BOUNDED BY SIZE AS WELL AS TIME (operator's spec, 2026-11-28: "<=25 MB
    per run, 23 s gap, repeat until under 5 MB"). `deadline` alone makes a
    run's work unpredictable -- the 2026-11-26 run spent its whole 120 s
    pruning and reclaimed 0.0 MB -- so a run that reaches `max_bytes`
    stops and leaves the rest to the next one, which starts after
    REPEAT_GAP_S. `max_bytes=None` lifts the cap.
    """
    if conn.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
        return 0
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
    cap_pages = (int(max_bytes // page_size)
                 if max_bytes and page_size > 0 else None)
    freed = 0
    while deadline is None or clock() < deadline:
        if cap_pages is not None and freed >= cap_pages:
            break
        before = conn.execute("PRAGMA freelist_count").fetchone()[0]
        if before == 0:
            break
        step = int(step_pages)
        if cap_pages is not None:
            # Never overshoot the cap by a whole step: the last step of a
            # capped run is trimmed to what is left of the budget.
            step = min(step, cap_pages - freed)
            if step <= 0:
                break
        conn.execute(f"PRAGMA incremental_vacuum({step})").fetchall()
        conn.commit()
        after = conn.execute("PRAGMA freelist_count").fetchone()[0]
        if after >= before:
            break            # nothing moved; do not spin
        freed += before - after
        sleep(pause)
    return freed


def checkpoint(conn: sqlite3.Connection) -> str:
    """Fold the write-ahead log back into the database and truncate it.

    A WAL that is never checkpointed to completion grows without bound
    while any reader keeps a snapshot open. TRUNCATE needs every reader out
    of the way for an instant; if one is not, this reports that and leaves
    it for the next run rather than waiting on it.
    """
    conn.execute("PRAGMA busy_timeout = 2000")
    try:
        busy, log_frames, done = conn.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.OperationalError as e:
        return f"skipped ({e})"
    if busy:
        return "partial (a reader was in the way; the next run finishes it)"
    return "complete, log truncated"


# --- the one full VACUUM -------------------------------------------------------

def writers_running(proc: str = "/proc") -> list[str]:
    """Processes that write this kind of database, by their command line.

    Evidence, not a promise: a flag saying "I stopped the poller" is true
    on the day it is written into a runbook and false on the day it is
    pasted. Returns [] on a system with no /proc, which cannot be checked
    this way -- the caller says so rather than assuming it is clear.
    """
    found, mine = [], str(os.getpid())
    try:
        entries = os.listdir(proc)
    except OSError:
        return []
    for pid in entries:
        if not pid.isdigit() or pid == mine:
            continue
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as handle:
                cmdline = handle.read().replace(b"\x00", b" ").decode(
                    "utf-8", "replace").strip()
        except OSError:
            continue
        if any(marker in cmdline for marker in WRITER_MARKERS):
            found.append(f"pid {pid}: {cmdline[:100]}")
    return found


def enable_auto_vacuum(path: str, *, proc: str = "/proc",
                       free_bytes=None) -> tuple[bool, str]:
    """Convert a database to INCREMENTAL auto-vacuum with one full VACUUM.

    Refuses -- changing nothing -- if anything is still writing, if the
    disk cannot hold a second copy, or if the database is not sound to
    begin with. A VACUUM of a corrupt database is a way to make a readable
    corrupt file into an unreadable one.
    """
    running = writers_running(proc)
    if running:
        return False, ("something is still writing to a gateway database:\n    "
                       + "\n    ".join(running)
                       + "\n  Stop the poller and the gateway client first. A "
                       "full VACUUM holds the database for its whole duration, "
                       "and a cashout that arrives meanwhile becomes a handpay.")
    sizes = file_sizes(path)
    need = int((sizes["db"] + sizes["-wal"]) * VACUUM_FREE_SPACE_FACTOR)
    free = (free_bytes if free_bytes is not None
            else shutil.disk_usage(os.path.dirname(os.path.abspath(path))).free)
    if free < need:
        return False, (f"not enough free disk: VACUUM writes a second copy. "
                       f"Need about {mb(need)}, have {mb(free)} (spec §6.5).")
    conn = open_gateway_db(path)
    try:
        if conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:
            return True, "already INCREMENTAL; nothing to do"
        verdict = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if verdict != "ok":
            return False, (f"integrity_check says {verdict!r}. Not vacuuming a "
                           "database that is not sound; copy it off first.")
        started = time.monotonic()
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        conn.execute("VACUUM")
        took = time.monotonic() - started
        mode = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        after = conn.execute("PRAGMA integrity_check").fetchone()[0]
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    if mode != 2 or journal != "wal" or after != "ok":
        return False, (f"VACUUM ran but left auto_vacuum={mode}, "
                       f"journal_mode={journal}, integrity_check={after!r}. "
                       "Do not start the poller on this file until that is "
                       "understood.")
    return True, (f"auto_vacuum is now INCREMENTAL. VACUUM took {took:.1f}s; "
                  f"{mb(sizes['db'])} -> {mb(file_sizes(path)['db'])}. "
                  "integrity_check ok, still WAL. From here `run` can return "
                  "space while the poller is running.")


# --- commands ----------------------------------------------------------------

def cmd_status(args) -> int:
    conn = open_gateway_db(args.db)
    facts, sizes = page_facts(conn), file_sizes(args.db)
    free = facts["freelist_count"] * facts["page_size"]
    print(f"{args.db}: {mb(sizes['db'])} (+ {mb(sizes['-wal'])} write-ahead log)")
    print(f"  journal_mode {facts['journal_mode']}, auto_vacuum "
          f"{AUTO_VACUUM_MODES.get(facts['auto_vacuum'], facts['auto_vacuum'])}")
    print(f"  free pages inside the file: {facts['freelist_count']} "
          f"({mb(free)}) -- what a vacuum could return")
    if facts["auto_vacuum"] != 2:
        print("  NOT in INCREMENTAL mode: `run` cannot return space on this "
              "database. Run `enable-auto-vacuum` once, with the poller "
              "stopped.")
    print("  drained tables (rows: total / acknowledged / waiting; kept "
          "after acknowledgement):")
    for table in prunable_tables(conn):
        total, acked = conn.execute(
            f'SELECT COUNT(*), COUNT(synced_at) FROM "{table}"').fetchone()
        keep = retention_hours(table)
        shown = f"{keep:g} h" if keep < 24 * 7 else f"{keep / 24:g} days"
        print(f"    {table:28s} {total:9d} / {acked:9d} / {total - acked:9d}"
              f"   {shown}")
    # meters_history had a special line here saying "NOT pruned: it does not
    # drain yet". Both halves were false by 2026-11-16 and the pruning gate
    # came off on 2026-11-18, so it now appears in the drained-table listing
    # above like any other table, with its own 72-hour window.
    return 0


def record_local_run(conn, outcome: str, summary: str,
                     *, enabled: bool = True) -> None:
    """Write this run into link_maintenance as source='local'.

    WHY THIS EXISTS. Until 2026-11-26 this script recorded nothing at all.
    Only the SERVER-requested path left a row, written by gateway/client.py,
    so a gateway whose systemd timer pruned faithfully twice a day was
    indistinguishable -- in the one table that answers "when was this
    database last maintained" -- from one where the timer had never been
    installed. That second case was real: the lab gateway ran for six days
    with no timer at all and the database went 80 MB -> 353 MB, and nothing
    anywhere could have said so. See HANDOVER.md §15m.

    The heartbeat now reports the last run from this table, which makes the
    gap worse than cosmetic: without this function a correctly-configured
    floor unit would report "never maintained" on every beat.

    source='local' rather than 'server' is not decoration. MAINTAIN_MAX_PER_HOUR
    in the client exists to stop a server hammering the gateway, and it counts
    'server' rows only -- a timer doing its job must not spend the server's
    budget and get the next real request refused.

    NEVER raises. Bookkeeping about maintenance must not be able to fail
    maintenance; an old database that predates the link schema simply gets
    no row.
    """
    if not enabled:
        return
    try:
        now = utc_now()
        conn.execute(
            "INSERT INTO link_maintenance (requested_at, options_json, "
            "outcome, finished_at, output, source) "
            "VALUES (?, NULL, ?, ?, ?, 'local')",
            (now, outcome, now, summary[:2000]))
        conn.commit()
    except sqlite3.Error as e:
        log(f"could not record this run in link_maintenance ({e}); the run "
            "itself was unaffected")


def cmd_run(args) -> int:
    conn = open_gateway_db(args.db)

    # BEFORE anything takes the write lock, including the prune. Both
    # schedulers -- the systemd timer and a server driving this tool -- get
    # the gate from here, so neither can forget it.
    if getattr(args, "require_zero_credits", False):
        ok, why = may_vacuum_now(
            conn, max_age_s=getattr(args, "credit_max_age_s", CREDIT_MAX_AGE_S))
        # OR OUT OF SERVICE. Operator's spec, 2026-11-28: "First check if
        # there's credit on the machine or not. If there's credit, then
        # check if the machine is out of service or not. if zero credit or
        # out of service: do the maintenance."
        #
        # A reserved cabinet cannot be cashed out by anyone, which is the
        # whole reason the credit gate exists -- so reserve removes the
        # same risk zero credits removes. Parking a machine for an hour is
        # routine on this floor and it was costing a maintenance window
        # every time: observed 26.4 h with nothing pruned because 500.00
        # restricted sat on a cabinet overnight.
        if not ok and out_of_service(conn):
            log(f"the credit gate says no ({why}) -- but the machine is OUT "
                f"OF SERVICE (A54: the last attendant-menu bracket carried "
                f"0x86), so nobody can cash out and the run proceeds.")
            ok, why = True, ""
        # AND THEN ACTIVITY, WHICHEVER WAY THE GATE WENT. Same spec: "even
        # the machine was out of service or had 0 credits; any rte event
        # such as attendant menu entered, ticket inserted, bill accepted,
        # etc will defer the maintenance for 10 minutes".
        #
        # This is the stronger of the two tests and it is deliberately not
        # replacing them. A machine at zero credits that somebody just fed
        # a ticket is about to have credits; a reserved machine whose
        # attendant is still at the menu is about to be released. Neither
        # is visible to a credit meter read seconds earlier.
        if ok:
            busy, seen = recent_activity(conn)
            if busy:
                ok = False
                why = (f"the machine was in use {ACTIVITY_QUIET_S / 60:.0f} "
                       f"min ago or less -- {seen}. Credits and reserve both "
                       f"said go ahead; activity overrides them, because a "
                       f"cashout can arrive before either changes.")
        if not ok:
            # Exit 0, not a failure: a deferral is this working correctly.
            # A non-zero status here would fill the journal with red for a
            # machine that simply had a player on it.
            log(f"deferred: {why}. Nothing was pruned or reclaimed; the next "
                "scheduled run will try again.")
            record_local_run(conn, "deferred", f"deferred: {why}",
                             enabled=not getattr(args, "no_record", False))
            return 0

    started = time.monotonic()
    deadline = started + args.max_seconds
    before, facts = file_sizes(args.db), page_facts(conn)

    if args.prune_acked or args.prune_acked_hours > 0:
        uniform = args.prune_acked_hours if args.prune_acked_hours > 0 else None
        rule = (f"older than {uniform:g}h" if uniform is not None else
                "past their retention ("
                + ", ".join(f"{t} {h:g}h" for t, h in sorted(RETENTION_HOURS.items())
                            if t not in NEVER_PRUNED)
                + f", everything else {DEFAULT_RETENTION_HOURS / 24:g} days)")
        deleted = prune_acked(conn, uniform, deadline=deadline)
        if deleted:
            log(f"pruned acknowledged rows {rule}: "
                + ", ".join(f"{t} {n}" for t, n in deleted.items()))
        else:
            log(f"no acknowledged rows {rule}; nothing pruned")
        # AFTER the prune, so it reports what is LEFT. Only when pruning is
        # on: with it off nothing is deleted by design, so every old row
        # would be "overdue" and this line would fire every run -- which is
        # how a warning gets ignored. The 30-day window exists for disaster
        # recovery, so being past it is not a tidiness question: it is
        # either the timer not firing or a run that cannot finish.
        behind = retention_overdue(conn)
        for table, over in sorted(behind.items()):
            keep = retention_hours(table)
            grace = RETENTION_OVERDUE_GRACE_HOURS
            if "unpruned" in over:
                log(f"ALERT: {table} still holds ACKNOWLEDGED rows "
                    f"{over['unpruned']:.0f}h past its {keep:g}h retention. "
                    f"More than {grace:g}h over means at least one scheduled "
                    "run did not prune them: check the timer fired, and that "
                    "a run is not hitting its time limit with work left.")
            if "undrained_age" in over:
                log(f"ALERT: {table} holds rows up to "
                    f"{over['undrained_age']:.0f}h old that the server has "
                    "still NOT acknowledged. Their retention has not even "
                    f"started -- it begins at the acknowledgement, so the "
                    f"{keep:g}h window has not yet applied to them -- and "
                    "§6.4 forbids deleting them meanwhile. They occupy the "
                    "disk all the same and nothing will reclaim them until "
                    "the server takes them. This is the DRAIN failing, not "
                    "the pruner.")
    else:
        log("pruning is off (no --prune-acked); nothing is deleted")

    if facts["auto_vacuum"] == 2:
        freed = incremental_vacuum(conn, deadline=deadline)
        left = conn.execute("PRAGMA freelist_count").fetchone()[0]
        log(f"returned {freed} page(s) ({mb(freed * facts['page_size'])}) to "
            "the filesystem"
            + (f"; {left} still free, continuing next run" if left else ""))
    else:
        free = facts["freelist_count"] * facts["page_size"]
        log(f"auto_vacuum is "
            f"{AUTO_VACUUM_MODES.get(facts['auto_vacuum'], facts['auto_vacuum'])}"
            f", so no space can be returned ({mb(free)} is free inside the "
            "file and will be reused). Run `enable-auto-vacuum` once with the "
            "poller stopped. This run did NOT vacuum.")

    log(f"write-ahead log checkpoint: {checkpoint(conn)}")
    after = file_sizes(args.db)
    summary = (f"database {mb(before['db'])} -> {mb(after['db'])}, log "
               f"{mb(before['-wal'])} -> {mb(after['-wal'])}, in "
               f"{time.monotonic() - started:.1f}s")
    log(summary)
    record_local_run(conn, "done", summary,
                     enabled=not getattr(args, "no_record", False))
    # Exit 0 even with an ALERT above: under a systemd timer a non-zero exit
    # marks the UNIT failed, and "maintenance failed" is not what happened.
    return 0


# Operator, 2026-11-19, after two hardware runs each returned ~8.5 MB in
# their 120 s with ~50 MB still free: "repeat run without waiting 12 hours;
# once it is less than 7 MB, it should still wait for the next cycle."
# Ten runs is twenty minutes; the pause gives the poller the database to
# itself between them.
REPEAT_MAX_RUNS = 10
# 23 SECONDS BETWEEN RUNS, not 5. Operator's spec, 2026-11-28: "25 MB per
# run, 23 s gap, repeat until under 5 MB." Kept as this one constant rather
# than adding a second beside it -- gateway/client.py's
# MAINTAIN_REPEAT_PAUSE_S must equal it, and a test asserts that, because two
# names for one interval is how the two repeat loops drifted in the first
# place (HANDOVER §15w).
#
# 23 is prime, like --interval 2.0's companions 593, 293 and 43, so the gaps
# do not beat against the sweeps.
REPEAT_PAUSE_S = 23.0


def cmd_run_repeating(args, *, sleep=time.sleep) -> int:
    """`run`, again and again while each run shrinks the file by at least
    --repeat-min-freed-mb. Without that option: exactly one run, as before.

    EVERY repeat is a whole cmd_run, so every repeat passes the credit
    gate again -- a player who sits down between two runs stops the
    series. A deferred run shrinks nothing, which is below any threshold,
    so it ends the series by the same rule and needs no case of its own.

    What a run "returned" is measured on the file, not taken from what it
    printed.

    BUT FILE SHRINKAGE ALONE IS THE WRONG STOP SIGNAL, and 2026-11-26 showed
    why. A run pruned **522,500** machine_events rows, spent its whole
    --max-seconds budget doing it, had no time left to vacuum, and returned
    0.0 MB. It left **27,194 free pages** inside the file. By the old rule
    that is "returned under 5.0 MB, stop" -- identical to a run with nothing
    left to do -- so the series ended at precisely the moment a second run
    would have found nothing to prune, spent its entire budget vacuuming, and
    handed back a hundred megabytes.

    So a run continues the series if it returned bytes OR if it left enough
    reclaimable pages behind AND it made progress. Progress is the file
    shrinking or the freelist growing; pruning does the latter. Without the
    progress test a database with auto_vacuum NONE -- where no page can ever
    be returned -- would run the full ten every cycle for nothing.
    """
    below = getattr(args, "repeat_min_freed_mb", 0) * 1_000_000

    def free_bytes() -> int:
        """Reclaimable pages sitting inside the file, in bytes.

        Catches broadly and returns 0 on any trouble: this is the loop's
        bookkeeping, and a database that cannot be opened for a PRAGMA must
        end the series quietly rather than raise out of a maintenance run
        that has already done its work.
        """
        conn = None
        try:
            conn = open_gateway_db(args.db)
            f = page_facts(conn)
            return int(f["freelist_count"]) * int(f["page_size"])
        except Exception:
            return 0
        finally:
            try:
                conn.close()
            except Exception:
                pass

    runs = 0
    while True:
        before = file_sizes(args.db)["db"]
        free_before = free_bytes()
        rc = cmd_run(args)
        runs += 1
        if rc != 0 or below <= 0:
            return rc
        gave = before - file_sizes(args.db)["db"]
        free_after = free_bytes()
        # The run did SOMETHING: the file shrank, or it pruned and the pages
        # it released are sitting in the freelist for the next run.
        progress = gave > 0 or free_after > free_before
        if gave < below and not (free_after >= below and progress):
            log(f"run {runs} returned {mb(max(gave, 0))}, under the "
                f"{args.repeat_min_freed_mb:g} MB that would repeat it, and "
                f"{mb(free_after)} is reclaimable; the next "
                "scheduled cycle continues")
            return rc
        if gave < below:
            log(f"run {runs} returned {mb(max(gave, 0))} to the filesystem "
                f"but freed {mb(free_after)} INSIDE the file -- it spent its "
                "budget pruning and had none left to vacuum. Running again so "
                "the next one can hand those pages back")
        if runs >= REPEAT_MAX_RUNS:
            log(f"run {runs} returned {mb(gave)} and more could follow, but "
                f"{REPEAT_MAX_RUNS} runs is the limit for one cycle; the "
                "next scheduled cycle continues")
            return rc
        log(f"run {runs} returned {mb(gave)}; running again in "
            f"{REPEAT_PAUSE_S:g}s")
        sleep(REPEAT_PAUSE_S)


def cmd_enable(args) -> int:
    ok, message = enable_auto_vacuum(args.db)
    print(message if ok else f"REFUSED: {message}", file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Scheduled maintenance for the gateway database: return "
        "free space, checkpoint the log, optionally prune rows the server "
        "has acknowledged. `run` is safe beside a running poller; "
        "`enable-auto-vacuum` is not and checks.")
    sub = parser.add_subparsers(dest="command", required=True)

    s = sub.add_parser("status", help="sizes, modes and what is waiting (read-only)")
    s.add_argument("--db", default="gateway.sqlite3")
    s.set_defaults(func=cmd_status)

    r = sub.add_parser("run", help="the scheduled job")
    r.add_argument("--db", default="gateway.sqlite3")
    r.add_argument("--prune-acked", action="store_true",
                   help="delete drained rows the server acknowledged longer "
                   "ago than their table's retention: "
                   f"{RETENTION_HOURS['machine_events']:g} hours for "
                   "machine_events, "
                   f"{DEFAULT_RETENTION_HOURS / 24:g} days for every other "
                   "drained table. Off by default. Unacknowledged rows are "
                   "never deleted.")
    r.add_argument("--prune-acked-hours", type=float, default=0.0,
                   metavar="HOURS",
                   help="instead of the per-table retention, delete "
                   "acknowledged rows older than this for EVERY drained "
                   "table. For tests and one-off clean-ups; the timer uses "
                   "--prune-acked.")
    r.add_argument("--require-zero-credits", action="store_true",
                   help="do nothing unless the machine's credit meter reads "
                        "zero. A cashout during maintenance cannot be "
                        "answered inside the ten seconds SAS 6.02 §15.7 "
                        "allows, so it becomes a handpay; credits are the "
                        "precondition for a cashout. OFF here and ON in the "
                        "timer's unit. A credit figure too stale to trust is "
                        "treated as 'do not', not as zero.")
    r.add_argument("--credit-max-age-s", type=float, default=CREDIT_MAX_AGE_S,
                   help="how fresh the credit figure must be for "
                        "--require-zero-credits to trust it "
                        "(default: %(default)s)")
    r.add_argument("--max-seconds", type=float, default=DEFAULT_MAX_SECONDS,
                   help="stop after this long even with work left "
                   "(default %(default)s); the next run continues")
    r.add_argument("--no-record", action="store_true",
                   help="do not write this run into link_maintenance. The "
                        "gateway client passes it, because the client already "
                        "keeps its own row for a server-requested run and two "
                        "rows for one run would double-count. A timer or a "
                        "person should leave it off.")
    r.add_argument("--repeat-min-freed-mb", type=float, default=0.0, metavar="MB",
                   help="run again straight away, up to "
                   f"{REPEAT_MAX_RUNS} times, for as long as a run shrinks "
                   "the database file by at least this much; then stop until "
                   "the next scheduled cycle. Every repeat checks the credit "
                   "gate again. Default 0: one run")
    r.set_defaults(func=cmd_run_repeating)

    e = sub.add_parser("enable-auto-vacuum",
                       help="ONE-TIME: convert the database so `run` can "
                       "return space. A full VACUUM; poller and gateway "
                       "client must be stopped")
    e.add_argument("--db", default="gateway.sqlite3")
    e.set_defaults(func=cmd_enable)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "prune_acked_hours", 0) < 0:
        print("--prune-acked-hours cannot be negative", file=sys.stderr)
        return 2
    if not os.path.exists(args.db):
        print(f"{args.db} does not exist; refusing to create an empty "
              "database by maintaining it.", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
