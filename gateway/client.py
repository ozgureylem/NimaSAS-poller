#!/usr/bin/env python3
"""The gateway client (spec §4.3, §10): the gateway's side of the server link.

    python3 -m gateway.client commission --db gateway.sqlite3 ...   (once)
    python3 -m gateway.client run --db gateway.sqlite3

This is the SECOND of the two processes §4.3 describes. The poller owns the
serial port and never opens a socket; this owns the socket and never opens
the serial port. They share one SQLite database, and everything that
passes between them is a row:

    poller writes                    this process
    -------------------------------  ----------------------------------------
    drained tables (synced_at NULL)  sends them on PULL_INVITE, sets
                                     synced_at on ACK (§10.4)
    validation_queries 'pending'     sends VALIDATION_QUERY, writes the
                                     VALIDATION_RESPONSE back (§9)
    validation_queries completion    sends REDEMPTION_RESULT
                                     writes validation_pool on a signed
                                     top-up or POOL_REPLACE (§7)

WHAT IT MAY INITIATE. §3: "only three kinds of gateway-initiated
transmission exist: the heartbeat, the ticket-in validation query, and the
rare ALERT frame." REDEMPTION_RESULT is the tail of a query. Nothing else
leaves this process unless the server invited it.

WHAT IS NOT BUILT, said here so it is not discovered on a floor:
ON_DEMAND_PULL (§10.7), ROTATE_KEY / REVOKE (§10.5) and DISABLE / ENABLE
(§8.1) are received, authenticated, refused with an ALERT naming them, and
otherwise ignored. A server that sends one learns immediately that this
gateway cannot do it.

A client fault must never stop polling (§4.3). That is structural here:
this is a different process, so the worst it can do to the poller is hold
the database write lock for one short transaction.

Standard library only. No pyserial, no asyncio: one connection, one
thread, one select() loop.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import getpass
import json
import os
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if __package__ in (None, ""):          # `python3 gateway/client.py`
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gateway import ed25519, frame, release, rotation

_UNSET = object()


def _slew_clock(offset_s: float) -> None:
    """Ask the kernel to slew the clock by `offset_s` (adjtime(3)). Raises
    OSError when it will not -- EPERM without CAP_SYS_TIME."""
    import ctypes
    import ctypes.util

    class Timeval(ctypes.Structure):
        _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]

    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6",
                       use_errno=True)
    whole = int(offset_s)
    micro = int(round((offset_s - whole) * 1_000_000))
    delta = Timeval(whole, micro)
    if libc.adjtime(ctypes.byref(delta), None) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _step_clock(epoch_seconds: float) -> None:
    """Set the clock outright. Only ever on the server's `force`."""
    time.clock_settime(time.CLOCK_REALTIME, epoch_seconds)
from gateway.db import (db_instance_id, ensure_link_schema, get_counter,
                        open_gateway_db, set_counter, utc_now)
from gateway import machine
from gateway.frame import MessageType
from gateway.pool import apply_batch, pool_status

HEARTBEAT_INTERVAL_S = 15.0        # §10.4: flat, no jitter
# THE FLOOR, not the threshold. This was a flat 10, derived in the comment
# as "20% of 50" -- the right rule frozen at one assumed pool size. The size
# is now recorded at every fill (pool_fills), so pool_status() computes
# max(this, 20% of it) and a 200-number pool asks for a refill at 40 rather
# than at 10. It must stay equal to the poller's DEFAULT_POOL_DEPTH_ALERT:
# the operator's alert and the server's refill trigger are the same number
# for the same pool, and a test asserts it.
POOL_LOW_WATER = 10                # §7.1 / §15
DRAIN_BYTE_BOUND = 64 * 1024       # §10.4
TICK_S = 0.02                      # how often validation_queries is read
RECONNECT_MIN_S, RECONNECT_MAX_S = 1.0, 15.0
# How long the server may say NOTHING before the link is presumed dead.
# Generous on purpose: being wrong costs one reconnect, being too eager
# costs a reconnect loop on a slow link. The server invites about once a
# second, so this is two orders of magnitude of headroom.
SERVER_SILENCE_TIMEOUT_S = 120.0
# §10.1: "a frame-completion timeout closes a connection feeding a
# legal-length frame one byte at a time." Starting value; §15 says
# "pending lab".
FRAME_COMPLETION_TIMEOUT_S = 10.0
# A machine whose meters_current row is older than this is reported
# offline. A full meter sweep is about 50 s, so anything tighter would
# report a healthy cabinet as down once a minute.
EGM_ONLINE_WINDOW_S = 120.0

# Money first. Within a table, oldest id first -- the order the poller
# received them (§11.1). Anything with a synced_at column that is not
# named here is drained after these, alphabetically.
DRAIN_PRIORITY = ("ticket_out_history", "ticket_in_events",
                  "ticket_in_completions", "handpay_queue",
                  "aft_transfer_completions", "machine_epochs")
# §6.2 said "the meters_history ring is never selected into the drain."
# SUPERSEDED by the operator's decision (b) of 2026-11-15; see below.
# meters_current is one row, replaced in place every cycle. It is a
# gauge of "now", carried in the heartbeat, and must never be drained --
# even if it one day has a synced_at column, which it may: the poller's
# `latest_c7_meters` view is `SELECT * FROM meters_current UNION ALL
# SELECT * FROM meters_history`, so the two tables must keep identical
# columns, and a synced_at added to one has to be added to both.
#
# meters_history is NOT here any more (operator's decision (b),
# 2026-11-15: meters drain to the server). It drains the day it has a
# synced_at column and not before -- drain_tables() requires one -- and
# that column is a change to the poller's schema, which is not this
# module's to make.
#
# THAT DAY ARRIVED, 2026-11-15/16. The column is on BOTH meter tables and
# meters_history drains; verified on hardware -- "meters_history drained?
# True, meters_current refused? True", nine tables draining. The sentence
# that used to end this paragraph ("Until then nothing about a gateway
# changes") read as present tense for a day after it stopped being true,
# and another session reading this file for the RamSys guide flagged it.
#
# meters_current still never drains, and the reason above is unchanged:
# it is one row replaced in place every cycle, a gauge of "now" carried
# in the heartbeat. Shipping it would hand the server the same meter over
# and over with no history behind it.
NEVER_DRAINED = frozenset({"meters_current"})
# A replay is a control primitive: it makes this gateway send again what it
# already sent. A confused or compromised server must not be able to keep
# a gateway re-draining forever, so the GATEWAY counts, whatever arrives.
REPLAY_MAX_PER_HOUR = 3
# Server-requested maintenance (examples/db_maintain.py run). The same
# reasoning as the replay limit: it is the server reaching into the
# gateway, so the gateway counts. Six an hour is ample for an operator
# testing and useless for a loop.
MAINTAIN_MAX_PER_HOUR = 6
# db_maintain stops itself at 120 s with work left. This is the client's
# own limit on top, for a run that has hung rather than one that is busy.
MAINTAIN_KILL_AFTER_S = 300.0
# "Wait for zero credits": the longest a server may ask the gateway to
# hold a deferred request (the timer comes round every twelve hours
# anyway), how often the client looks at the credit figure while holding
# one, and the least time between two starts of the tool for one request.
# The last matters when the figure reads zero but is stale: the tool
# refuses a stale figure, and without a spacing the client would start it
# again on every look.
# "Repeat until little comes back" (operator, 2026-11-19, after two
# hardware runs returned 8.6 and 8.5 MB each with ~50 MB still free): one
# request may run the tool again while each run shrinks the file by at
# least the amount the server names. Every run is a fresh start of the
# tool, so EVERY run passes the zero-credit gate again. Ten runs is twenty
# minutes of work at the tool's own 120 s limit; the pause lets the poller
# and the drain have the database to themselves in between.
MAINTAIN_REPEAT_MAX_RUNS = 10
# 23 s between runs, and it MUST equal examples/db_maintain.py's
# REPEAT_PAUSE_S so a server-driven series and a timer-driven series pace
# identically. A test asserts that. Operator's spec, 2026-11-28.
MAINTAIN_REPEAT_PAUSE_S = 23.0
MAINTAIN_REPEAT_MAX_BYTES = 1 << 40
MAINTAIN_WAIT_MAX_S = 12 * 3600
MAINTAIN_WAIT_LOOK_S = 2.0
# TEN MINUTES between attempts on a deferred machine, per the operator's
# spec: "check deferred machine every 10 minutes to get 0 zero credit or out
# of service". Thirty seconds was a lab cadence -- it re-read the credit
# meter 120 times an hour to be told the same thing, and the activity rule
# now defers for ten minutes anyway, so anything shorter cannot succeed.
MAINTAIN_WAIT_RETRY_S = 600.0
MAINTAIN_SCRIPT = Path(__file__).resolve().parent.parent / "examples" / "db_maintain.py"

# A release of this gateway's own code, sent by the server
# (gateway/release.py). Pieces are asked for one at a time, so a slow or
# interrupted link costs a resume and not a restart.
UPDATE_PIECE_MAX = 64 * 1024
# How often the credit figure is looked at while a fetched release waits
# for the machine to be idle, and how long the root-owned installer is
# given to pick up a request before this client says nobody did.
UPDATE_LOOK_S = 2.0
UPDATE_PICKUP_S = 120.0

UNSUPPORTED = {
    MessageType.ON_DEMAND_PULL: "ON_DEMAND_PULL (§10.7)",
    MessageType.REVOKE: "REVOKE (§10.5)",
    MessageType.DISABLE: "DISABLE (§8.1)",
    MessageType.ENABLE: "ENABLE (§8.1)",
}


def log(message: str) -> None:
    print(f"[{utc_now()}] {message}", flush=True)


# --- configuration: counters for state, a key file for secrets ------------

def load_keyfile(path: Path) -> dict:
    """The gateway's key material: its HMAC key and the server's PUBLIC
    pool-signing key (§10.5). A file beside the database rather than a row
    inside it, because the database is the thing that gets copied off a
    gateway for analysis and a key must not travel with it."""
    try:
        data = json.loads(path.read_text())
        cfg = {"client_id": str(data["client_id"]),
               "hmac_key": bytes.fromhex(data["hmac_key"]),
               "server_public_key": bytes.fromhex(data["server_public_key"]),
               "server_host": str(data["server_host"]),
               "server_port": int(data["server_port"]),
               # A key rotation that has been answered and not yet
               # confirmed (gateway/rotation.py). All three or none.
               "next_key": (bytes.fromhex(data["next_key"])
                            if data.get("next_key") else None),
               "rotation_id": data.get("rotation_id") or None,
               "rotation_g_pub": data.get("rotation_g_pub") or None,
               "keyfile": path}
    except (OSError, KeyError, TypeError, ValueError) as e:
        raise SystemExit(
            f"cannot use key file {path}: {type(e).__name__}: {e}\n"
            "  Create it with `python3 -m gateway.client commission ...` "
            "using the values the server printed when it commissioned this "
            "gateway.")
    frame.encode_client_id(cfg["client_id"])        # raises on a bad id
    if len(cfg["hmac_key"]) < 16:
        raise SystemExit(f"{path}: hmac_key is {len(cfg['hmac_key'])} bytes; "
                         "refusing a key shorter than 16")
    if len(cfg["server_public_key"]) != ed25519.PUBLIC_KEY_BYTES:
        raise SystemExit(f"{path}: server_public_key must be "
                         f"{ed25519.PUBLIC_KEY_BYTES} bytes of hex")
    return cfg



def save_keyfile(cfg: dict) -> None:
    """Write the key file back, durably, without ever leaving a moment
    when the gateway has no key on disk.

    A new file, forced to the disk, renamed over the old one: a power cut
    at any instant leaves either the whole old file or the whole new one.
    That matters here more than anywhere. A gateway that answered a
    rotation and lost the derived key to a half-written file would be
    holding a key the server is about to stop accepting.

    A Link built without a key file (a test, with its key in memory) has
    nowhere to write and keeps the change in memory only.
    """
    path = cfg.get("keyfile")
    if path is None:
        return
    path = Path(path)
    data = {"client_id": cfg["client_id"], "hmac_key": cfg["hmac_key"].hex(),
            "server_public_key": cfg["server_public_key"].hex(),
            "server_host": cfg["server_host"], "server_port": cfg["server_port"]}
    if cfg.get("next_key"):
        data.update(next_key=cfg["next_key"].hex(),
                    rotation_id=cfg["rotation_id"],
                    rotation_g_pub=cfg["rotation_g_pub"])
    temporary = path.with_name(path.name + ".new")
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    try:
        directory = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        pass                 # not every filesystem lets a directory be synced


def claim_single_instance(db_path: str):
    """Refuse to be the second gateway client on one database.

    §10.3 gives the link a tx sequence counter and an rx floor, and both
    live in the database. TWO PROCESSES CANNOT SHARE THEM: each reads,
    increments and writes the same `tx_seq`, so the frames they send
    interleave out of order, the server rejects them, and it closes the
    connection with "nothing valid in 10s". Each client then reconnects
    -- and because the backoff resets on every successful CONNECT,
    before the frames start failing, it reconnects immediately. Two
    clients therefore produce a permanent one-per-second connect storm
    rather than a visible error.

    Observed on the lab gateway 2026-11-13T01:52, after an earlier
    client was started twice: sixty connects in sixty seconds, each from
    a new source port, then "closing, nothing valid in 10s". Nothing in
    either process said what was wrong, because from each one's own
    point of view it had connected.

    The poller already has this property for free -- it holds the serial
    port exclusively, so a second one cannot start. The client has no
    such resource, so the lock is explicit.

    Returns the open lock file, which must be kept referenced for as long
    as the process runs; the lock is released when it closes.
    """
    lock_path = Path(db_path).with_suffix(".client.lock")
    try:
        import fcntl
    except ImportError:                                   # not POSIX
        log(f"note: no fcntl on this platform, so {lock_path.name} is "
            "advisory only. Do not start a second gateway client against "
            "this database: §10.3's sequence counters cannot be shared.")
        return None
    handle = open(lock_path, "a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.seek(0)
        holder = handle.read().strip() or "an unknown pid"
        handle.close()
        raise SystemExit(
            f"another gateway client already holds {lock_path} "
            f"(started by {holder}).\n"
            "§10.3's tx sequence counter lives in the database and cannot "
            "be shared: two clients interleave their frames, the server "
            "rejects them, and both reconnect once a second forever.\n"
            "Stop the other one first:  pkill -f 'gateway.client run'")
    handle.seek(0)
    handle.truncate()
    handle.write(f"pid {os.getpid()}\n")
    handle.flush()
    return handle


def default_keyfile(db: str) -> Path:
    return Path(db).with_suffix(".linkkey.json")


# --- the drain -------------------------------------------------------------

def drain_tables(conn: sqlite3.Connection, only: frozenset | None = None) -> list[str]:
    """Every table with BOTH an `id` and a `synced_at` column, read from the
    database rather than from a list in this file -- a table the poller
    gains tomorrow is drained without anyone remembering to add it here."""
    found = []
    for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"):
        if name in NEVER_DRAINED or name.startswith("sqlite_"):
            continue
        cols = {row[1] for row in conn.execute(f'PRAGMA table_info("{name}")')}
        if {"id", "synced_at"} <= cols and (only is None or name in only):
            found.append(name)
    return (sorted((t for t in found if t in DRAIN_PRIORITY),
                   key=DRAIN_PRIORITY.index)
            + sorted(t for t in found if t not in DRAIN_PRIORITY))


def ensure_drain_indexes(conn: sqlite3.Connection, tables: list[str]) -> None:
    """A PARTIAL index over the undrained rows of each table.

    Without it, "what is still to send?" is a scan of the whole table, and
    the answer is asked for on every invitation. On a gateway whose
    machine_events holds a million acknowledged rows that is a million
    rows read to find none -- once a second. The partial index holds only
    rows where synced_at IS NULL, so it is as small as the backlog and
    empty when the gateway is caught up.

    It costs the poller one tiny index entry per event written, and it is
    created by the client, not the poller, because a gateway with no server
    link has no use for it.
    """
    for table in tables:
        try:
            conn.execute(
                f'CREATE INDEX IF NOT EXISTS "idx_{table}_undrained" '
                f'ON "{table}" (id) WHERE synced_at IS NULL')
        except sqlite3.OperationalError as e:
            log(f"could not index {table} for the drain ({e}); it still "
                "drains, by table scan")
    conn.commit()


def queue_depth(conn: sqlite3.Connection, tables: list[str]) -> int:
    return sum(conn.execute(
        f'SELECT COUNT(*) FROM "{t}" WHERE synced_at IS NULL').fetchone()[0]
        for t in tables)


def money_depth(conn: sqlite3.Connection, tables: list[str]) -> int:
    """Undrained rows in the MONEY tables alone -- DRAIN_PRIORITY, which
    this file already orders first and already calls "money first".

    `queue_depth` is one total, and after a server loss it is dominated by
    machine_events: 573,666 of 597,558 rows on 2026-11-28, with the ticket
    tables making up 341. A floor waiting for `queue_depth` to reach zero
    waits for the events; a floor waiting to know whether a ticket was
    redeemed waits only for this, and on that night it was satisfied
    within two seconds of the replay opening.

    Counted over the partial index `ensure_drain_indexes` builds, so it is
    as cheap as the backlog is small and free when there is none.
    """
    return sum(conn.execute(
        f'SELECT COUNT(*) FROM "{t}" WHERE synced_at IS NULL').fetchone()[0]
        for t in tables if t in DRAIN_PRIORITY)


def collect_events(conn: sqlite3.Connection, tables: list[str],
                   max_events: int, byte_bound: int = DRAIN_BYTE_BOUND,
                   epochs: list[dict] | None = None):
    """Up to `max_events` rows or `byte_bound` bytes, whichever first (§10.4).

    Returns (events, oversize). `oversize` lists rows that can never be sent
    because one row alone exceeds the byte bound: §10.4 says such a row
    "would stall the gateway silently while it appears healthy -- treat as
    an anomaly and alert; do not build chunking". They are reported and
    skipped so the rows behind them still drain.
    """
    events, oversize, used = [], [], 0
    for table in tables:
        if len(events) >= max_events:
            break
        cursor = conn.execute(
            f'SELECT * FROM "{table}" WHERE synced_at IS NULL ORDER BY id '
            f'LIMIT ?', (max_events - len(events) + 8,))
        columns = [c[0] for c in cursor.description]
        for raw in cursor.fetchall():
            row = {c: (v.hex() if isinstance(v, (bytes, bytearray)) else v)
                   for c, v in zip(columns, raw) if c != "synced_at"}
            event = {"table": table, "id": row["id"], "row": row}
            if epochs is not None:
                # WHICH MACHINE this row came from. One gateway carried
                # between cabinets drains every one of them under the same
                # client_id; without this the server cannot tell them
                # apart. See gateway/machine.py for how it is decided and
                # where that decision is soft.
                event["epoch_id"] = machine.epoch_for(epochs, row)
            size = len(json.dumps(event, separators=(",", ":")))
            if size > byte_bound:
                oversize.append((table, row["id"], size))
                continue
            if used + size > byte_bound or len(events) >= max_events:
                return events, oversize
            events.append(event)
            used += size
    return events, oversize


def acked_high_water(conn: sqlite3.Connection, tables: list[str]) -> dict:
    """{table: the highest id the server has acknowledged}, for every
    drained table with at least one acknowledged row.

    This is what lets a server notice, with nobody telling it, that it has
    LOST rows it once acknowledged -- a restore from backup. The server
    compares each figure with the newest row it actually holds; if the
    gateway's is higher, the difference is rows that exist only here.

    Read from `counters`, where apply_ack() keeps it, and not by scanning:
    "the newest acknowledged row" behind a large undrained backlog is a
    walk over the whole backlog, and this runs every heartbeat on a
    gateway whose storage is fifty times slower than a bench.
    """
    out = {}
    for table in tables:
        value = get_counter(conn, f"acked_max:{table}")
        if value is None:
            # First run on a database that was drained before this counter
            # existed. Pay for the scan once and remember the answer.
            row = conn.execute(
                f'SELECT id FROM "{table}" WHERE synced_at IS NOT NULL '
                f'ORDER BY id DESC LIMIT 1').fetchone()
            value = row[0] if row else 0
            set_counter(conn, f"acked_max:{table}", value)
            conn.commit()
        if int(value) > 0:
            out[table] = int(value)
    return out


def apply_replay(conn: sqlite3.Connection, request, instance: str,
                 tables: list[str], *, now_fn=utc_now) -> tuple[bool, str, dict]:
    """Put acknowledged rows back in the drain, because the server says it
    no longer holds them. Returns (applied, reason, {table: rows}).

    WHY IT EXISTS. The gateway keeps drained rows for 72 hours or 30 days
    as the server's backup of last resort (the retention spec, 2026-11-15).
    But the drain only ever selects rows with no synced_at, so after a
    server restore those rows sat here, inside the window, and would never
    be sent. This is the other half of that promise.

    BY ROW ID, NOT BY TIME. The request says, per table, the last id the
    server holds, and everything above it drains again. Not "since T":
    machine_events ids are arrival order within one collection path, a
    slower path files older events under newer ids, and a cut by time
    would re-send some rows twice and miss others. Ids are the row's
    identity on the wire and the drain acknowledges them in id order per
    table, so "above N" is exactly the set a restore lost.

    THREE REFUSALS, each recorded:
      * a request for another database. A restored server asking a
        RE-IMAGED gateway for "everything after row 4000" would otherwise
        get a different database's rows 4000 onward.
      * more than REPLAY_MAX_PER_HOUR that actually moved rows.
      * a request that is not the shape of one.
    A table this gateway does not drain is ignored, not refused: the
    server may know of tables an older gateway never had.
    """
    now = now_fn()

    def record(outcome, reason, after, rows):
        conn.execute(
            "INSERT INTO link_replays (requested_at, outcome, reason, "
            "after_json, rows_json) VALUES (?, ?, ?, ?, ?)",
            (now, outcome, reason,
             json.dumps(after, sort_keys=True) if after is not None else None,
             json.dumps(rows, sort_keys=True) if rows is not None else None))
        conn.commit()

    try:
        if request["db_instance_id"] != instance:
            raise LookupError(
                f"asked to replay database {request['db_instance_id']!r}; "
                f"this gateway's is {instance!r}")
        after = request["after"]
        if not isinstance(after, dict) or not after:
            raise ValueError("no tables named")
        wanted = {}
        for table, last in after.items():
            if isinstance(last, bool) or not isinstance(last, int) or last < 0:
                raise ValueError(f"{table}: {last!r} is not a row id")
            if table in tables:
                wanted[table] = last
    except (KeyError, TypeError, ValueError, LookupError) as e:
        reason = f"{type(e).__name__}: {e}"
        record("refused", reason, None, None)
        return False, reason, {}

    recent = conn.execute(
        "SELECT COUNT(*) FROM link_replays WHERE outcome = 'applied' AND "
        "rows_json <> '{}' AND datetime(requested_at) > datetime(?, '-1 hour')",
        (now,)).fetchone()[0]
    if recent >= REPLAY_MAX_PER_HOUR:
        reason = (f"{recent} replays in the last hour; this gateway allows "
                  f"{REPLAY_MAX_PER_HOUR}")
        record("refused", reason, wanted, None)
        return False, reason, {}

    rows = {}
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table, last in sorted(wanted.items()):
            count = conn.execute(
                f'UPDATE "{table}" SET synced_at = NULL '
                f'WHERE id > ? AND synced_at IS NOT NULL', (last,)).rowcount
            if count:
                rows[table] = count
            # The server holds nothing above `last`, so neither does this.
            set_counter(conn, f"acked_max:{table}", last)
        conn.execute(
            "INSERT INTO link_replays (requested_at, outcome, reason, "
            "after_json, rows_json) VALUES (?, 'applied', NULL, ?, ?)",
            (now, json.dumps(wanted, sort_keys=True),
             json.dumps(rows, sort_keys=True)))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return True, "", rows


def apply_ack(conn: sqlite3.Connection, acks, instance: str,
              tables: list[str]) -> int:
    """Set synced_at for exactly the rows the server names, and only for
    THIS database's instance id. §6.2: synced_at "is set only by the drain
    client on a durable-commit ACK"."""
    now, done = utc_now(), 0
    allowed = set(tables)
    highest: dict[str, int] = {}
    for ack in acks if isinstance(acks, list) else []:
        try:
            if ack["db_instance_id"] != instance or ack["table"] not in allowed:
                continue
            row_id = int(ack["id"])
            changed = conn.execute(
                f'UPDATE "{ack["table"]}" SET synced_at = ? '
                f'WHERE id = ? AND synced_at IS NULL', (now, row_id)).rowcount
            done += changed
            if changed:
                highest[ack["table"]] = max(highest.get(ack["table"], 0), row_id)
        except (KeyError, TypeError, ValueError):
            continue
    # The high-water mark the heartbeat reports, kept in the same
    # transaction as the acknowledgements it summarises.
    for table, row_id in highest.items():
        if row_id > int(get_counter(conn, f"acked_max:{table}", "0")):
            set_counter(conn, f"acked_max:{table}", row_id)
    conn.commit()
    return done


# --- the heartbeat ---------------------------------------------------------

def _seconds_since(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        then = datetime.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=datetime.timezone.utc)
    return (datetime.datetime.now(datetime.timezone.utc) - then).total_seconds()


def credits_on_this_machine(conn):
    """The credit on the cabinet THIS gateway is on now, or None.

    A gateway carries its database from one cabinet to the next. The
    newest credit sample is then the PREVIOUS cabinet's until the poller
    takes one here, and until 2026-12-06 both readers of it -- the
    heartbeat's `credit_meter` and the client's "is the machine empty
    yet?" before maintenance -- used it as this machine's. Measured on
    the poller's side with the same query: a cabinet pulled with 38,000
    on the clock, its replacement reporting 0, the answer 38,000. The
    direction that costs money is the other one: old cabinet empty, a
    customer playing the new one, and maintenance started on a "zero".

    The rule, the same one the poller's session code uses
    (`stamp_is_current`):

      * take the NEWEST reading and judge it. Never filter by epoch: a
        filter reaches PAST the refused row to an older one, which is
        older and of unknown provenance;
      * refuse it only on a KNOWN change -- its epoch and the current
        epoch both read, and different. An unknown epoch on either side
        is an absence of information, not evidence of a swap.

    Table C-7's own credit gauge in `meters_current` is the fallback,
    then the single-meter one; that row is rewritten every sweep and is
    judged the same way. None means "not known for this machine", and a
    caller must not read it as zero.
    """
    live = None
    for sql in ("SELECT id FROM machine_epochs WHERE ended_at IS NULL "
                "ORDER BY id DESC LIMIT 1",
                "SELECT epoch_id FROM meters_current WHERE id = 1"):
        live = _optional(conn, sql)
        if live is not None:
            break

    def judged(with_epoch: str, without_epoch: str):
        try:
            row = conn.execute(with_epoch).fetchone()
        except sqlite3.OperationalError:
            # A database from before the epoch column: nothing to judge by.
            value = _optional(conn, without_epoch)
            return value, True
        if row is None or row[0] is None:
            return None, True
        known_change = (row[1] is not None and live is not None
                        and int(row[1]) != int(live))
        return (None, False) if known_change else (row[0], True)

    credits, mine = judged(
        "SELECT credits, epoch_id FROM credit_samples ORDER BY id DESC LIMIT 1",
        "SELECT credits FROM credit_samples ORDER BY id DESC LIMIT 1")
    if credits is not None:
        return credits
    for column in ("c7_current_credits", "sm_current_credits"):
        value, _ = judged(
            f"SELECT {column}, epoch_id FROM meters_current WHERE id = 1",
            f"SELECT {column} FROM meters_current WHERE id = 1")
        if value is not None:
            return value
    return None


def _optional(conn, sql: str):
    """A read that answers None when the table or column is not there. The
    client may start against a database the poller has not created yet, and
    a heartbeat that says "unknown" is better than no heartbeat."""
    try:
        row = conn.execute(sql).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None



def sas_link_status(conn: sqlite3.Connection) -> dict | None:
    """What the poller last said about the serial link, with its own age.

    None when the poller has never written the row -- an older gateway, or
    one that has not started since the table was added. null says "this
    gateway cannot tell you", which is honest; a default of "up" would be a
    guess about the one thing being asked.
    """
    try:
        row = conn.execute(
            "SELECT state, since, updated_at, attempt, max_attempts, detail "
            "FROM sas_link_status WHERE one = 1").fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    state, since, updated_at, attempt, max_attempts, detail = row
    return {
        "state": state,
        "since": since,
        # How long the poller has held this opinion, and how long since it
        # last confirmed it. A large said_s_ago on state 'up' is the
        # poller-is-gone case.
        "for_s": _seconds_since(since),
        "said_s_ago": _seconds_since(updated_at),
        "attempt": attempt,
        "max_attempts": max_attempts,
        "detail": detail,
    }


def identity_freshness(conn: sqlite3.Connection) -> dict:
    """When the open epoch's name was last confirmed by a read that named
    the cabinet, and when this poller run began.

    `read_at` is null when the name has never been confirmed, and on a
    database from before the column existed. Null is reported as null:
    the server reads it as "no claim", which is the safe reading.
    """
    row = None
    try:
        row = conn.execute(
            "SELECT id, identity_read_at FROM machine_epochs "
            "WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        pass
    return {
        "epoch_id": row[0] if row else None,
        "read_at": row[1] if row else None,
        "poller_started_at": _optional(
            conn, "SELECT at FROM poller_lifecycle WHERE event = 'started' "
                  "ORDER BY id DESC LIMIT 1"),
    }


# The systemd unit whose timer maintains THIS gateway's database. A floor
# unit has one; the lab box has two databases and therefore two units, which
# is why this is a flag rather than a constant. The maintenance PARAMETERS
# are identical between them -- operator, 2026-11-26: "We're getting the
# gateway ready for a live floor, we can't use two different parameters."
# Only the database path and the unit name differ, because they must.
DEFAULT_MAINTENANCE_TIMER = "nimasas-db-maintain.timer"
# Asked of systemd, not of the database, so it is cached: the heartbeat
# fires every 15 s and a subprocess per beat is 5,760 forks a day on a
# 1 GHz 32-bit gateway, to answer a question that changes when a human runs
# systemctl.
MAINTENANCE_TIMER_RECHECK_S = 900.0
_TIMER_CACHE: dict = {"unit": None, "at": None, "state": None}


def maintenance_timer_state(unit: str = DEFAULT_MAINTENANCE_TIMER, *,
                            clock=time.monotonic, run=None,
                            cache: dict | None = None) -> str | None:
    """'active' | 'inactive' | 'absent', or None when we cannot tell.

    None and 'absent' are DIFFERENT and the server must not merge them.
    'absent' is a measurement: systemd was asked and said the unit is not
    installed -- which is the 2026-11-26 failure, where the lab gateway ran
    six days with no timer and grew 80 MB -> 353 MB in silence. None means
    the question could not be put (no systemctl, a non-Linux host, the call
    failed), and reporting that as 'absent' would cry wolf on every gateway
    that is merely hard to interrogate.
    """
    cache = _TIMER_CACHE if cache is None else cache
    now = clock()
    if (cache.get("unit") == unit and cache.get("at") is not None
            and now - cache["at"] < MAINTENANCE_TIMER_RECHECK_S):
        return cache["state"]
    runner = run if run is not None else subprocess.run
    state: str | None = None
    try:
        done = runner(["systemctl", "show", unit,
                       "--property=LoadState", "--property=ActiveState"],
                      capture_output=True, text=True, timeout=10)
        fields = dict(
            line.split("=", 1) for line in (done.stdout or "").splitlines()
            if "=" in line)
        load = fields.get("LoadState")
        if load == "not-found":
            state = "absent"
        elif load:
            state = "active" if fields.get("ActiveState") == "active" else "inactive"
    except (OSError, ValueError, subprocess.SubprocessError):
        state = None
    cache.update({"unit": unit, "at": now, "state": state})
    return state


# OTHER TIMERS THIS GATEWAY IS ASKED TO VOUCH FOR. The maintenance timer
# above is reported because a job that is not installed says nothing, and
# silence looks like health. The same is true of any other periodic check
# a deployment adds, so the heartbeat can carry the state of more units:
# the ones named, comma-separated, in the environment variable below.
#
# NOTHING IS NAMED BY DEFAULT, and then nothing is asked of systemd and
# the heartbeat carries an empty object. A gateway that is not told about
# an extra timer behaves exactly as it did before this existed.
#
# Each unit has its OWN cache. Sharing one would make the units evict
# each other and fork systemctl on every heartbeat.
WATCH_TIMERS_ENV = "NIMASAS_WATCH_TIMERS"
_WATCHED_CACHES: dict = {}


def watched_timers(environ=None, **kw) -> dict:
    """{unit: 'active' | 'inactive' | 'absent' | None} for every unit named
    in WATCH_TIMERS_ENV. Report only: nothing here acts on the answer."""
    named = (os.environ if environ is None else environ).get(
        WATCH_TIMERS_ENV, "")
    out = {}
    for unit in (u.strip() for u in named.split(",")):
        if not unit or len(out) >= 8:
            continue
        cache = kw.get("caches", _WATCHED_CACHES).setdefault(
            unit, {"unit": None, "at": None, "state": None})
        out[unit] = maintenance_timer_state(
            unit, cache=cache,
            **{k: v for k, v in kw.items() if k in ("clock", "run")})
    return out


# HOW THIS BOX CAN BE ENTERED, for the server to see. A gateway that was
# installed from the server has remote login switched off and its
# logins locked at the end of the installation, and after that the
# server has no way to look: this says it over the link. `remote_login`
# is asked of systemd now; `logins` is what the installer wrote down at
# the moment it locked them (login name -> L locked, P usable, NP none),
# so it is a record of that moment and `locked_at` says when. Report
# only: nothing here acts on the answer.
ACCESS_UNITS = ("ssh.service", "sshd.service", "ssh.socket")
ACCESS_REPORT = "access-report"
_ACCESS_CACHES: dict = {}


def access_status(db_path: str, **kw) -> dict:
    logins, locked_at = {}, None
    try:
        report = os.path.join(os.path.dirname(os.path.abspath(db_path)),
                              ACCESS_REPORT)
        with open(report, encoding="utf-8") as handle:
            for line in handle.read(4096).splitlines()[:16]:
                key, _, value = line.partition("=")
                if key == "at":
                    locked_at = value.strip() or None
                elif key.startswith("login.") and len(key) > 6:
                    logins[key[6:]] = value.strip() or None
    except OSError:
        logins = None                  # never written: not a box set up that way
    remote = {}
    for unit in ACCESS_UNITS:
        cache = kw.get("caches", _ACCESS_CACHES).setdefault(
            unit, {"unit": None, "at": None, "state": None})
        remote[unit] = maintenance_timer_state(
            unit, cache=cache,
            **{k: v for k, v in kw.items() if k in ("clock", "run")})
    return {"remote_login": remote, "logins": logins, "locked_at": locked_at}


def maintenance_status(conn: sqlite3.Connection, unit: str = DEFAULT_MAINTENANCE_TIMER,
                       **kw) -> dict:
    """What the server needs to answer "is this gateway being maintained?"

    Both halves matter and neither is sufficient. `last_done_at` says whether
    the job is happening; `timer` says WHY it is not, which is the difference
    between a gateway that deferred twice today because a player was sitting
    at it and one where nobody ran the install step.
    """
    def one(where: str):
        try:
            return conn.execute(
                "SELECT requested_at, outcome FROM link_maintenance "
                f"WHERE {where} ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.Error:
            return None

    done = one("outcome = 'done'")
    attempt = one("outcome <> 'refused'")
    since = _seconds_since(done[0]) if done else None
    return {
        "timer": maintenance_timer_state(unit, **kw),
        "timer_unit": unit,
        "last_done_at": done[0] if done else None,
        "since_done_h": None if since is None else round(since / 3600.0, 2),
        "last_attempt_at": attempt[0] if attempt else None,
        "last_attempt_outcome": attempt[1] if attempt else None,
    }


def build_heartbeat(conn: sqlite3.Connection, tables: list[str], db_path: str,
                    *, maintenance_timer: str = DEFAULT_MAINTENANCE_TIMER) -> dict:
    """§10.4 and Appendix B.3. Fields this gateway cannot yet measure are
    sent as null, never as a plausible-looking default: `last_poll_ms` and
    `headroom_pct` are not recorded anywhere the client can read."""
    age = _seconds_since(_optional(conn, "SELECT polled_at FROM meters_current"))
    credits = credits_on_this_machine(conn)
    try:
        stat = os.statvfs(os.path.dirname(os.path.abspath(db_path)))
        disk_critical = stat.f_bavail * stat.f_frsize < 32 * 1024 * 1024
    except (AttributeError, OSError):      # no statvfs on Windows
        disk_critical = None
    # THE SAME DISK AS NUMBERS. `disk_critical` only speaks under 32 MB
    # free, which is too late to do anything about. With the figures the
    # server can see a gateway filling weeks ahead -- one that has been
    # cut off from it, say, and so is pruning nothing, because a gateway
    # only deletes rows the server has confirmed it holds.
    disk = None
    try:
        usage = shutil.disk_usage(os.path.dirname(os.path.abspath(db_path)))
        size = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                size += os.path.getsize(db_path + suffix)
            except OSError:
                pass
        disk = {"free_bytes": usage.free, "total_bytes": usage.total,
                "db_bytes": size}
    except OSError:
        pass
    try:
        pool = pool_status(conn, low_water=POOL_LOW_WATER)
    except sqlite3.OperationalError:
        # Cannot read the pool: ASK FOR ONE ANYWAY. A refill nobody needed
        # is a few numbers wasted; a refill nobody sent is every cashout
        # becoming a handpay.
        pool = {"available_ids": 0, "low_water": True,
                "active_batch_uuid": None, "pool_epoch": 0}
    return {
        "timestamp": utc_now(),
        "queue_depth": queue_depth(conn, tables),
        "money_depth": money_depth(conn, tables),
        "pool_status": pool,
        "egm_status": {
            "online": age is not None and age < EGM_ONLINE_WINDOW_S,
            "meters_age_s": None if age is None else round(age, 1),
            "sas_version": _optional(
                conn, "SELECT sas_version FROM machine_epochs "
                      "ORDER BY id DESC LIMIT 1"),
            "last_poll_ms": None, "headroom_pct": None},
        # THE SERIAL LINK, AS THE POLLER SEES IT -- which is not the same
        # question as egm_status.online above.
        #
        # online is derived from how stale meters_current is, and a stale
        # meter table has two causes that need opposite responses: the
        # cable is out and the poller is reopening it, or the poller itself
        # is gone and systemd is restarting it. Pairing what the poller
        # SAID about the link with how recently it WROTE separates them:
        #
        #   state 'up',           meters fresh  -> healthy
        #   state 'reconnecting', meters stale  -> cable out, poller fighting
        #   state 'up',           meters stale  -> poller gone or wedged
        #   state 'down',         meters stale  -> poller gave up; supervisor
        #
        # This client process keeps heartbeating either way, so the server
        # hears about a dead poller from a live client.
        "sas_link": sas_link_status(conn),
        "disk_critical": disk_critical,
        "disk": disk,
        # IS THIS GATEWAY BEING MAINTAINED, and if not, why not. Added
        # 2026-11-26 after the lab gateway ran six days with no maintenance
        # timer installed -- service active, link up, heartbeat green, and
        # the database growing 80 MB -> 353 MB with nothing able to say so.
        # At ~1,000 units "did somebody enable the timer on that one" is not
        # answerable by looking at the fleet unless the fleet reports it.
        "maintenance": maintenance_status(conn, maintenance_timer),
        "timers": watched_timers(),
        "access": access_status(db_path),
        "credit_meter": credits,
        # The cabinet this gateway is on NOW: the open machine epoch, with
        # the serial and asset number the poller read off the wire. null
        # until the poller has identified one -- never a guess.
        "machine": machine.current(machine.read_epochs(conn)),
        # WHEN THAT NAME WAS LAST READ OFF THE CABINET. The open epoch
        # keeps its serial and asset when the poller is moved onto a
        # cabinet that gives neither, so the name alone can be the
        # previous cabinet's. The server decides what a stale name is
        # worth; this only reports the three times it needs.
        "identity": identity_freshness(conn),
    }


# --- the link --------------------------------------------------------------

class Link:
    """One authenticated connection, and the two counters §10.3 persists."""

    def __init__(self, conn: sqlite3.Connection, cfg: dict, db_path: str,
                 only_tables: frozenset | None = None,
                 maintenance_timer: str = DEFAULT_MAINTENANCE_TIMER):
        self.conn, self.cfg, self.db_path = conn, cfg, db_path
        self.only_tables = only_tables
        self.maintenance_timer = maintenance_timer
        self._release_digest = _UNSET
        self.sock: socket.socket | None = None
        self.buffer = bytearray()
        self.buffer_since: float | None = None
        self.instance = db_instance_id(conn)
        self.tables: list[str] = []
        # A server-requested maintenance run: (process, its output file,
        # link_maintenance row id, monotonic start), and a finished result
        # still waiting to be told to the server.
        self.maintenance = None
        self.maintenance_report: tuple | None = None
        # Set when a frame under the derived key has just been seen, so the
        # next heartbeat goes at once: under a typed key the server gives
        # nothing, and the pool should not wait fifteen seconds for the
        # key that earns it.
        self.key_just_rotated = False
        # A release being fetched or waiting to be installed:
        # {"manifest", "now", "wait", "deadline", "next_look", "asked_at",
        #  "said"}.
        self.update: dict | None = None
        # What the root-owned installer left behind for the last request,
        # still to be told to the server.
        self.update_report: tuple | None = None
        # When a restart was handed to the installer, so that silence can
        # be told from success.
        self.restart_asked_at: float | None = None
        self.updates_dir = Path(db_path).resolve().parent / "updates"
        # A request that was deferred and asked to wait for zero credits:
        # {"command", "row_id", "deadline", "next_look", "next_start",
        #  "waited_from", "why"}. In memory only -- a client restart drops
        # it, and the server is told nothing further about that request.
        self.maintenance_wait: dict | None = None
        # How long to leave a deferred machine before asking again. Ten
        # minutes on a real gateway, per the operator's 2026-11-28 spec.
        # Overridable ONLY so the end-to-end test can outwait it, exactly
        # like --busy-timeout-ms: that test drives real processes and a real
        # clock, so a ten-minute cadence would make it a ten-minute test.
        self.wait_retry_s: float = MAINTAIN_WAIT_RETRY_S
        # A request that asked to be repeated: {"command", "row_id",
        # "below", "runs": [bytes each run gave back], "pending",
        # "next_start"}. In memory only, like the wait.
        self.maintenance_repeat: dict | None = None
        self.indexed: frozenset = frozenset()

    # -- sending --

    def send(self, message_type: int, payload: dict) -> None:
        """A fresh seq on every send, persisted BEFORE the bytes leave
        (§10.3: "synchronous write per frame"). If the process dies between
        the commit and the send, a number is skipped, which the server
        accepts; the other order would reuse one, which it must not."""
        seq = int(get_counter(self.conn, "tx_seq", "0")) + 1
        set_counter(self.conn, "tx_seq", seq)
        self.conn.commit()
        data = frame.encode(client_id=self.cfg["client_id"],
                            message_type=message_type, seq=seq,
                            payload=payload, key=self.cfg["hmac_key"])
        self.sock.sendall(data)

    def alert(self, kind: str, detail: str, *, quiet: bool = False) -> bool:
        """True if the frame went out, False if the link refused it.

        Every caller but one ignores the answer, because for them the log
        line above is the record and a dropped alert is subsumed by the link
        going down. `_alert_link_down_once` needs it: a once-only alert that
        counted a FAILED send as done would make the 3am give-up silent
        again, which is the whole thing it exists to prevent.
        """
        if not quiet:      # a retry of something already logged
            log(f"ALERT {kind}: {detail}")
        try:
            self.send(MessageType.ALERT, {"timestamp": utc_now(),
                                          "kind": kind, "detail": detail})
            return True
        except OSError:
            return False   # logged above; the link is going down anyway

    def _alert_link_down_once(self, link: dict | None) -> None:
        """Operator, 2026-11-18: `state: "down"` raises a ONE-TIME alert.

        `down` means the poller used all ten reconnect attempts and exited.
        Until now that reached the server only as a FIELD somebody had to
        read, so a gateway gave up quietly -- the opposite of the "loud"
        property the reconnect loop claims for itself.

        Three decisions in here, none of them arbitrary:

        * `reconnecting` does NOT alert. A cable seated badly could flap for
          an hour; ten attempts take 3.3 minutes, and alerting on each
          transition would train somebody to ignore the channel.
        * ONCE is keyed on the gauge's `since`, not on a boolean. `since`
          changes only when the state changes, so the same give-up cannot
          alert twice even if this process restarts and re-reads the row --
          while a link that recovers and gives up AGAIN has a new `since`
          and is a new alert, which it should be.
        * The marker is written only if the send SUCCEEDED, so an alert lost
          to a dead socket is retried on the next heartbeat rather than
          counted as delivered.
        """
        if not link or link.get("state") != "down":
            return
        # A gauge with no `since` is malformed, but it still gets one alert:
        # the default below is "", so "unknown" differs from it exactly once.
        since = str(link.get("since") or "unknown")
        if get_counter(self.conn, "sas_link_down_alerted", "") == since:
            return
        attempt, cap = link.get("attempt"), link.get("max_attempts")
        tried = f" after {attempt} of {cap} attempts" if attempt and cap else ""
        held = link.get("for_s")
        age = f", down for {held:.0f}s" if isinstance(held, (int, float)) else ""
        said = link.get("detail") or "no detail recorded"
        if self.alert("sas_link_down",
                      f"the poller gave up reopening the serial port{tried}"
                      f"{age}; nothing is polling this cabinet until the "
                      f"link is restored (since {since}: {said})"):
            set_counter(self.conn, "sas_link_down_alerted", since)
            self.conn.commit()

    # -- receiving --

    def _rx_floor(self, _client_id: str) -> int:
        return int(get_counter(self.conn, "rx_seq_floor", "0"))

    def frames(self):
        """Yield every complete, authentic frame in the buffer.

        A frame that fails authentication is dropped and alerted, never
        processed (§10.3). The stream stays usable afterwards because the
        length prefix was sane; a length that is NOT sane means the stream
        itself cannot be trusted, and the connection is closed.
        """
        while True:
            try:
                got = frame.decode(
                    bytes(self.buffer),
                    key_for=self._keys_for,
                    seq_floor=self._rx_floor,
                    expect_direction=frame.SERVER_TO_GATEWAY)
            except frame.FrameTooShort:
                return
            except (frame.FrameLengthInvalid, frame.FrameVersionUnsupported) as e:
                raise ConnectionError(f"unusable stream: {e}")
            except frame.FrameError as e:
                size = 4 + int.from_bytes(self.buffer[:4], "big")
                del self.buffer[:size]
                self.alert("frame_rejected", f"{type(e).__name__}: {e}")
                continue
            del self.buffer[:got.size]
            set_counter(self.conn, "rx_seq_floor", got.seq)
            self.conn.commit()
            self._key_seen(got.key_index)
            yield got

    # -- the time, which the server is the authority for --

    def on_time_sync(self, sent, *, now_fn=None, slew=None, step=None) -> None:
        """Once a day the server says what time it is. Bring this
        gateway's clock to it WITHOUT A JUMP where that is possible.

            under 0.2 s        nothing to do
            up to max_slew_s   SLEW: the kernel runs the clock very
                               slightly fast or slow until it has caught
                               up (about 0.5 ms a second, so 5 s takes
                               under three hours). The clock never jumps
                               and never runs backwards, so no timestamp
                               this gateway writes goes out of order.
            beyond that        LEFT ALONE and reported. That much is not
                               drift, it is a dead clock battery or a
                               wrong reference, and a person decides.
            ... with `force`   STEPPED, because a person did decide
                               (`time-sync force` on the server).

        Whatever happens is written to `clock_adjustments`, which drains.
        Durations on this gateway are measured on the monotonic clock, so
        no timer, lease or session rule is disturbed by any of this.

        Setting the clock needs CAP_SYS_TIME, which the unit file grants
        this process and nothing else. Without it the attempt is refused
        by the kernel, recorded as such, and reported.
        """
        if not isinstance(sent, dict):
            return
        try:
            server_now = datetime.datetime.fromisoformat(sent["server_now"])
            limit = float(sent.get("max_slew_s", 60.0))
        except (KeyError, TypeError, ValueError):
            log(f"time sync ignored: unreadable {sent!r}")
            return
        local = (now_fn or (lambda: datetime.datetime.now(
            datetime.timezone.utc)))()
        offset = (server_now - local).total_seconds()
        action, detail = "in_step", None
        try:
            if abs(offset) < 0.2:
                pass
            elif abs(offset) <= limit:
                (slew or _slew_clock)(offset)
                action = "slewed"
            elif sent.get("force"):
                (step or _step_clock)(server_now.timestamp())
                action, detail = "stepped", "forced by the server"
            else:
                action = "left"
                detail = (f"over the {limit:.0f} s this gateway corrects by "
                          "itself; a person must decide")
        except OSError as e:
            action, detail = "refused", (
                f"{type(e).__name__}: {e}. This process needs CAP_SYS_TIME "
                "(the unit file of a current release grants it)")
        self.conn.execute(
            "INSERT INTO clock_adjustments (at, server_now, offset_s, action, "
            "detail) VALUES (?, ?, ?, ?, ?)",
            (local.isoformat(), server_now.isoformat(), offset, action, detail))
        self.conn.commit()
        log(f"time sync: server is {offset:+.3f} s from this clock -> {action}"
            + (f" ({detail})" if detail else ""))
        if action in ("left", "refused", "stepped"):
            self.alert("time_sync_" + action,
                       f"clock was {offset:+.1f} s from the server's"
                       + (f": {detail}" if detail else ""))

    # -- the gaming day, which only the server knows --

    def on_gaming_day(self, payload: dict) -> None:
        """The cashdesk has closed the gaming day.

        The gaming day is a CMS matter: "cashdesk is the authority to
        close the gaming day and open a new gaming day anytime"
        (operator). A gateway cannot know it, so it is told. This process
        does not touch the session tables -- the poller owns them -- it
        leaves a note, and the poller's next cycle writes the `split` row
        if a session is open. One note per day, however often the server
        repeats itself.
        """
        day = payload.get("day") if isinstance(payload, dict) else None
        if isinstance(day, bool) or not isinstance(day, int) or day < 1:
            log(f"gaming-day close ignored: no day number in {payload!r}")
            return
        seen = self.conn.execute(
            "SELECT 1 FROM session_inbox WHERE kind = 'gaming_day_close' "
            "AND reference = ?", (str(day),)).fetchone()
        if seen:
            return
        # `late` is the SERVER's word: this gateway was not connected at
        # the close and is being told afterwards, for the record. The
        # poller then writes nothing -- a split row would mark the wrong
        # moment -- and the server divides the sessions itself. Operator,
        # 2026-12-03: "server is the only authority. Gateway is to
        # monitor, record, report."
        late = 1 if payload.get("late") else 0
        said_at = payload.get("closed_at")
        self.conn.execute(
            "INSERT INTO session_inbox (kind, reference, received_at, "
            "said_at, late) VALUES ('gaming_day_close', ?, ?, ?, ?)",
            (str(day), utc_now(),
             said_at if isinstance(said_at, str) else None, late))
        self.conn.commit()
        log(f"gaming day {day} closed by the server at {said_at}"
            + ("; told late, recorded only" if late else
               "; left for the poller"))

    def on_session_params(self, sent) -> None:
        """The session parameters the server wants in force. They ride on
        every pull invitation; only a new version is written."""
        if not isinstance(sent, dict):
            return
        version = sent.get("version")
        if isinstance(version, bool) or not isinstance(version, int):
            return
        held = self.conn.execute(
            "SELECT version FROM session_params WHERE id = 1").fetchone()
        if held and held[0] == version:
            return
        self.conn.execute(
            "INSERT OR REPLACE INTO session_params (id, version, params_json, "
            "received_at) VALUES (1, ?, ?, ?)",
            (version, json.dumps(sent, sort_keys=True), utc_now()))
        self.conn.commit()
        log(f"session parameters version {version} received from the server")

    # -- a release of this gateway's code, from the server --

    def on_restart(self, payload: dict) -> None:
        """The server says: restart these services.

        This process restarts nothing. It cannot: it is unprivileged and
        sandboxed. It writes two short words into a request that the
        root-owned step acts on (gateway/update.py), which turns them
        into unit names from its own fixed table.

        NOT GATED ON CREDITS, unlike an update. The operator, 2026-11-30:
        a restart is asked for because the poller is not working
        properly, and what a poller in that state says about credits
        cannot be relied on.

        If the client is among the services named, this process is about
        to be stopped. The outcome is then reported by the one that
        starts in its place.
        """
        names = payload.get("services") if isinstance(payload, dict) else None
        # ["box"], alone, is the rung above: reboot this gateway. It is
        # asked for only after a restart of the poller has not helped.
        box = names == ["box"]
        if not box and (not isinstance(names, list) or not names
                        or any(n not in ("poller", "client") for n in names)):
            self.alert("restart_refused", "a restart names 'poller' and/or "
                       f"'client', or 'box' alone, not {names!r}")
            return
        request = self.updates_dir / "request.json"
        if request.exists():
            self.alert("restart_refused", "the installer is busy with an "
                       "earlier request; ask again in a moment")
            return
        try:
            self.updates_dir.mkdir(parents=True, exist_ok=True)
            temporary = request.with_name("request.json.new")
            temporary.write_text(json.dumps(
                {"action": "reboot"} if box else
                {"action": "restart", "services": names}))
            os.replace(temporary, request)
        except OSError as e:
            self.alert("restart_failed", f"cannot write the request: {e}")
            return
        self.restart_asked_at = time.monotonic()
        log(f"restart of {' and '.join(names)} handed to the installer")

    def _archive(self, version: str) -> Path:
        return self.updates_dir / f"{version}.tar.gz"

    def on_update_offer(self, payload: dict) -> None:
        """The server says: move to this release.

        THE SIGNATURE IS CHECKED BEFORE A BYTE IS ASKED FOR. The offer is
        a short signed statement -- this version, this many bytes, this
        hash -- so a release the server did not sign costs the gateway
        nothing, not even the download.

        This process cannot install anything, by construction: it has no
        write access outside its data directory. It fetches the archive
        there, checks it, and writes a request that a root-owned unit
        acts on (gateway/update.py), which checks everything again.
        """
        try:
            manifest = release.check_manifest(self.cfg["server_public_key"],
                                              payload)
        except release.ReleaseError as e:
            self.alert("update_refused", str(e))
            return
        version = manifest["version"]
        if version == release.running_version(__file__):
            self.alert("update_done", f"already running {version}")
            return
        wait = payload.get("wait_for_zero_s", 0)
        if isinstance(wait, bool) or not isinstance(wait, int) or wait < 0:
            self.alert("update_refused", "wait_for_zero_s must be a whole "
                       f"number of seconds, got {wait!r}")
            return
        try:
            self.updates_dir.mkdir(parents=True, exist_ok=True)
            for stale in self.updates_dir.glob("*.part"):
                if stale.name != f"{version}.tar.gz.part":
                    stale.unlink()
        except OSError as e:
            self.alert("update_failed", f"cannot use {self.updates_dir}: {e}")
            return
        self.update = {"manifest": manifest, "now": payload.get("now") is True,
                       "said": False, "wait": wait,
                       "deadline": time.monotonic() + wait,
                       "next_look": 0.0, "asked_at": None}
        archive = self._archive(version)
        try:
            if archive.exists():
                release.check_archive(self.cfg["server_public_key"], manifest,
                                      archive.read_bytes())
                log(f"update: release {version} was already fetched")
                self._update_fetched()
                return
        except (release.ReleaseError, OSError):
            archive.unlink(missing_ok=True)
        part = archive.with_name(archive.name + ".part")
        have = part.stat().st_size if part.exists() else 0
        if have > manifest["size"]:
            part.unlink()
            have = 0
        log(f"update: fetching release {version} "
            f"({manifest['size']} bytes, from {have})")
        self.send(MessageType.UPDATE_WANT, {"version": version, "offset": have})

    def on_update_data(self, payload: dict) -> None:
        if self.update is None:
            return                       # a piece of something abandoned
        manifest = self.update["manifest"]
        version = manifest["version"]
        part = self._archive(version).with_name(f"{version}.tar.gz.part")
        try:
            have = part.stat().st_size if part.exists() else 0
            if payload.get("version") != version or payload.get("offset") != have:
                return                   # not the piece that was asked for
            piece = base64.b64decode(payload["data"], validate=True)
            if not 0 < len(piece) <= UPDATE_PIECE_MAX \
                    or have + len(piece) > manifest["size"]:
                raise ValueError(f"a piece of {len(piece)} bytes at {have}")
            with open(part, "ab") as handle:
                handle.write(piece)
                handle.flush()
                os.fsync(handle.fileno())
            have += len(piece)
            if have < manifest["size"]:
                self.send(MessageType.UPDATE_WANT,
                          {"version": version, "offset": have})
                return
            release.check_archive(self.cfg["server_public_key"], manifest,
                                  part.read_bytes())
            os.replace(part, self._archive(version))
        except (KeyError, TypeError, ValueError, OSError,
                release.ReleaseError) as e:
            part.unlink(missing_ok=True)
            self.update = None
            self.alert("update_failed", f"release {version} could not be "
                       f"fetched: {type(e).__name__}: {e}. Nothing was "
                       "installed.")
            return
        self._update_fetched()

    def _update_fetched(self) -> None:
        manifest = self.update["manifest"]
        (self.updates_dir / f"{manifest['version']}.json").write_text(
            json.dumps(manifest))
        self.alert("update_staged",
                   f"release {manifest['version']} is fetched and verified "
                   f"({manifest['size']} bytes); "
                   + ("installing now" if self.update["now"] else
                      "installing when the machine holds no credits"))
        self.pump_update()

    def pump_update(self, *, clock=None) -> None:
        """Called every tick. Hands a fetched release to the installer when
        the machine is idle (or at once, if told to), notices if nothing
        picks the request up, and reports the last install's outcome."""
        clock = clock or time.monotonic
        self._collect_update_result()
        if self.update_report is not None and self.sock is not None:
            if self.alert(*self.update_report, quiet=True):
                self.update_report = None
        request = self.updates_dir / "request.json"
        if self.restart_asked_at is not None:
            if not request.exists():
                self.restart_asked_at = None      # taken; its result follows
            elif clock() - self.restart_asked_at > UPDATE_PICKUP_S:
                request.unlink(missing_ok=True)
                self.restart_asked_at = None
                self.alert("restart_failed",
                           "the restart was handed to the installer and "
                           f"nothing picked it up in {UPDATE_PICKUP_S:.0f}s. "
                           "Is nimasas-release-apply.path enabled on this "
                           "gateway? Nothing was restarted.")
        update = self.update
        if update is None:
            return
        now = clock()
        version = update["manifest"]["version"]
        if update["asked_at"] is not None:
            if request.exists() and now - update["asked_at"] > UPDATE_PICKUP_S:
                request.unlink(missing_ok=True)
                self.update = None
                self.alert("update_failed",
                           f"release {version} was handed to the installer "
                           f"and nothing picked it up in {UPDATE_PICKUP_S:.0f}s. "
                           "Is nimasas-release-apply.path enabled on this "
                           "gateway? (`deploy/install_gateway.py install` "
                           "enables it.) Nothing was installed.")
            return
        if not self._archive(version).exists():
            return                       # still fetching
        if not update["now"]:
            if now < update["next_look"]:
                return
            update["next_look"] = now + UPDATE_LOOK_S
            try:
                idle = self._credits_read_zero()
            except sqlite3.Error:
                return
            if not idle:
                if now >= update["deadline"]:
                    self.update = None
                    self.alert("update_deferred",
                               f"release {version} is fetched and was NOT "
                               f"installed: the machine held credits for the "
                               f"whole {update['wait'] / 60:.0f} min. It is "
                               "kept; ask again and nothing is fetched twice.")
                elif not update["said"]:
                    update["said"] = True
                    self.alert("update_waiting",
                               f"release {version}: the machine holds "
                               "credits; installing when they read zero, for "
                               f"up to {update['wait'] / 60:.0f} min")
                return
        temporary = request.with_name("request.json.new")
        temporary.write_text(json.dumps({"version": version}))
        os.replace(temporary, request)
        update["asked_at"] = now
        log(f"update: release {version} handed to the installer; this "
            "client is about to be restarted by it")

    def _collect_update_result(self) -> None:
        """The installer's verdict on the last request. It restarts this
        client as part of installing, so the outcome is usually read by
        the process that came up afterwards -- which is the point: a
        client that can read it and say so is running."""
        result = self.updates_dir / "result.json"
        try:
            data = json.loads(result.read_text())
            result.unlink()
        except (OSError, ValueError):
            return
        outcome = str(data.get("outcome"))
        if outcome not in ("done", "failed", "refused"):
            outcome = "failed"
        if data.get("what") in ("restart", "reboot"):
            what = str(data.get("what"))
            self.restart_asked_at = None
            self.update_report = (f"{what}_{outcome}", str(data.get("detail")))
            log(f"{what} {outcome}: {data.get('detail')}")
            return
        self.update = None
        self.update_report = (
            f"update_{outcome}",
            f"{data.get('detail')} [this client is running release "
            f"{release.running_version(__file__) or 'unknown'}]")
        log(f"update {outcome}: {data.get('detail')}")

    # -- key rotation (gateway/rotation.py) --

    def _keys_for(self, client_id: str):
        """The derived key first while a rotation waits to be confirmed,
        then the current one: the server signs with the new key as soon as
        it has it, and until then with the old."""
        if client_id != self.cfg["client_id"]:
            return None
        if self.cfg.get("next_key"):
            return (self.cfg["next_key"], self.cfg["hmac_key"])
        return self.cfg["hmac_key"]

    def _key_seen(self, key_index: int) -> None:
        """The server has signed a frame with the derived key, so it holds
        it. From this frame on, that is this gateway's key and the old one
        is forgotten -- on disk first, then in memory."""
        if not self.cfg.get("next_key") or key_index != 0:
            return
        old = dict(self.cfg)
        self.cfg.update(hmac_key=self.cfg["next_key"], next_key=None,
                        rotation_id=None, rotation_g_pub=None)
        try:
            save_keyfile(self.cfg)
        except OSError as e:
            # Not written, so not adopted: after a restart this gateway
            # would come back with the old key and both ends must still
            # agree. The server keeps accepting the old one meanwhile.
            self.cfg.update(old)
            self.alert("key_store_failed", f"{type(e).__name__}: {e}")
            return
        log("key rotated: now on the key agreed with the server; the "
            "previous one is forgotten")
        self.key_just_rotated = True

    def on_rotate_key(self, payload: dict) -> None:
        """Answer the server's half of a key exchange with ours.

        NOTHING IS BELIEVED UNTIL THE SIGNATURE IS CHECKED. The frame was
        authenticated with the current key, which is exactly the key this
        exists to stop trusting: someone who saw it typed can forge the
        frame. They cannot forge the signature on the public half, which
        is made with the key that signs validation pools.

        On a bad signature: no answer, the current key kept, an alert.

        THE DERIVED KEY IS ON DISK BEFORE THE ANSWER LEAVES. If the answer
        went first and the power failed, the server would hold a key this
        gateway had never stored.

        A REPEATED REQUEST GETS THE SAME ANSWER and derives nothing. The
        first answer was lost; the server still has the private half that
        matches it, and a second derivation would be a key it can never
        reach.
        """
        try:
            rotation_id = bytes.fromhex(payload["rotation_id"])
            s_pub = bytes.fromhex(payload["s_pub"])
            s_sig = bytes.fromhex(payload["s_sig"])
            message = rotation.signed_message(self.cfg["client_id"],
                                              rotation_id, s_pub)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            self.alert("rotation_refused", f"malformed ROTATE_KEY: {e}")
            return
        if (self.cfg.get("next_key")
                and self.cfg.get("rotation_id") == rotation_id.hex()):
            self.send(MessageType.ROTATE_ACK,
                      {"rotation_id": rotation_id.hex(),
                       "g_pub": self.cfg["rotation_g_pub"]})
            return
        if not ed25519.verify(self.cfg["server_public_key"], message, s_sig):
            self.alert("rotation_signature_failure",
                       "ROTATE_KEY was authenticated with this gateway's key "
                       "but its public half is NOT signed by the server. "
                       "Not answered; the key is unchanged. Somebody who "
                       "knows this gateway's key is in the path.")
            return
        g_priv, g_pub = rotation.keypair()
        try:
            shared = rotation.shared_secret(g_priv, s_pub)
        except ValueError as e:
            self.alert("rotation_refused", str(e))
            return
        new_key = rotation.derive_key(self.cfg["hmac_key"], shared,
                                      self.cfg["client_id"], rotation_id,
                                      s_pub, g_pub)
        del g_priv, shared
        old = dict(self.cfg)
        self.cfg.update(next_key=new_key, rotation_id=rotation_id.hex(),
                        rotation_g_pub=g_pub.hex())
        try:
            save_keyfile(self.cfg)
        except OSError as e:
            self.cfg.update(old)
            self.alert("key_store_failed", f"{type(e).__name__}: {e}")
            return
        log("key rotation: answered the server's exchange; waiting to see "
            "it use the new key")
        self.send(MessageType.ROTATE_ACK, {"rotation_id": rotation_id.hex(),
                                           "g_pub": g_pub.hex()})

    # -- handlers --

    def on_pool(self, batch, *, replace: bool) -> None:
        if not isinstance(batch, dict):
            self.alert("pool_rejected", "pool batch is not an object")
            return
        try:
            result = apply_batch(self.conn, client_id=self.cfg["client_id"],
                                 batch=batch,
                                 public_key=self.cfg["server_public_key"],
                                 replace=replace)
        except sqlite3.Error as e:
            # §6.5 / B.2: a failed pool write is an alert, never a shrug.
            self.alert("pool_write_failed", f"{type(e).__name__}: {e}")
            return
        kind = "POOL_REPLACE" if replace else "top-up"
        if result.alert:
            self.alert("pool_rejected", f"{kind} {result.verdict}: {result.detail}")
        else:
            log(f"pool {kind} {result.verdict}: {result.detail}")
        # The acknowledgement IS the heartbeat's epoch report (§7.4, §10.2).
        # Send one now rather than up to 15 s from now, so the server stops
        # treating two epochs as live as soon as it truthfully can.
        self.heartbeat()

    def on_replay(self, request) -> None:
        applied, reason, rows = apply_replay(self.conn, request, self.instance,
                                             self.tables)
        if not applied:
            self.alert("replay_refused", reason)
            return
        total = sum(rows.values())
        log(f"REPLAY applied: {total} acknowledged row(s) back in the drain "
            f"({rows or 'nothing above what the server holds'})")
        # Told to the server through the alert channel on purpose: it is
        # the one stream a person reads, and "this gateway is re-sending
        # 40,000 rows because you asked" should not be inferred from load.
        if total:
            self.alert("replay_applied",
                       f"{total} row(s) will drain again: {rows}")

    # -- maintenance the server asked for --

    def on_maintain(self, request, *, clock=time.monotonic) -> None:
        """Start `db_maintain.py run` because the server asked.

        The gateway is headless: after commissioning nobody logs in, so
        the only parties that can decide "prune and reclaim NOW" are the
        timer on the gateway and the server. This is the server's way.

        WHAT THE SERVER MAY CHOOSE, and it is two switches and nothing
        else: whether to prune acknowledged rows, and whether to insist on
        zero credits first. It cannot name a database, a path, a retention
        or an argument. The command line is assembled HERE from fixed
        strings; nothing from the request reaches it but those two
        booleans. A request key this does not know is ignored.

        The credit gate defaults ON and stays on unless the server says
        otherwise in so many words, because of what it guards: a cashout
        that arrives while the write path is busy runs out its ten seconds
        (§15.7) and becomes a handpay.

        IT RUNS AS A SEPARATE PROCESS, and this function returns at once.
        A run can take two minutes; this loop also carries every ticket-in
        question to the server, and a ticket must not wait behind
        housekeeping. The outcome goes back as an ALERT when the process
        ends (pump_maintenance), and is kept in link_maintenance either
        way.

        Never `enable-auto-vacuum`. That is a full VACUUM, it needs the
        poller stopped, and it is not something to start from a distance.
        """
        now = utc_now()

        def refuse(reason, options=None):
            self.conn.execute(
                "INSERT INTO link_maintenance (requested_at, options_json, "
                "outcome, finished_at, output) VALUES (?, ?, 'refused', ?, ?)",
                (now, json.dumps(options, sort_keys=True) if options else None,
                 now, reason))
            self.conn.commit()
            self.alert("maintenance_refused", reason)

        if not isinstance(request, dict):
            refuse("the request is not an object")
            return
        options = {}
        for key, default in (("prune_acked", True),
                             ("require_zero_credits", True)):
            value = request.get(key, default)
            if not isinstance(value, bool):
                refuse(f"{key} must be true or false, got {value!r}")
                return
            options[key] = value
        wait_s = request.get("wait_for_zero_s", 0)
        if (isinstance(wait_s, bool) or not isinstance(wait_s, int)
                or not 0 <= wait_s <= MAINTAIN_WAIT_MAX_S):
            refuse("wait_for_zero_s must be a whole number of seconds from 0 "
                   f"to {MAINTAIN_WAIT_MAX_S}, got {wait_s!r}")
            return
        if wait_s and not options["require_zero_credits"]:
            refuse("wait_for_zero_s makes no sense with the credit gate off",
                   options)
            return
        options["wait_for_zero_s"] = wait_s
        below = request.get("repeat_min_freed_bytes", 0)
        if (isinstance(below, bool) or not isinstance(below, int)
                or not 0 <= below <= MAINTAIN_REPEAT_MAX_BYTES):
            refuse("repeat_min_freed_bytes must be a whole number of bytes from 0 "
                   f"to {MAINTAIN_REPEAT_MAX_BYTES}, got {below!r}")
            return
        options["repeat_min_freed_bytes"] = below
        if self.maintenance_repeat is not None:
            refuse("an earlier request is still repeating", options)
            return
        if self.maintenance is not None:
            refuse("a maintenance run is already in progress", options)
            return
        if self.maintenance_wait is not None:
            refuse("an earlier request is still waiting for zero credits",
                   options)
            return
        # source='server' ONLY. This limit exists to stop a SERVER hammering
        # the gateway; a local timer doing its scheduled job must not spend
        # the server's budget and get the next real request refused. Rows
        # written before the column existed default to 'server', which is
        # what they all were.
        recent = self.conn.execute(
            "SELECT COUNT(*) FROM link_maintenance WHERE outcome <> 'refused' "
            "AND source = 'server' "
            "AND datetime(requested_at) > datetime(?, '-1 hour')",
            (now,)).fetchone()[0]
        if recent >= MAINTAIN_MAX_PER_HOUR:
            refuse(f"{recent} maintenance runs in the last hour; this gateway "
                   f"allows {MAINTAIN_MAX_PER_HOUR}", options)
            return
        if not MAINTAIN_SCRIPT.exists():
            refuse(f"{MAINTAIN_SCRIPT} is not in this checkout", options)
            return

        # --no-record: db_maintain.py writes its own link_maintenance row
        # (source='local') since 2026-11-26, and this method writes one too.
        # Without the flag a server-requested run would appear twice.
        command = [sys.executable, str(MAINTAIN_SCRIPT), "run",
                   "--db", self.db_path, "--no-record"]
        if options["prune_acked"]:
            command.append("--prune-acked")
        if options["require_zero_credits"]:
            command.append("--require-zero-credits")
        size = self._db_bytes()
        # Captured BEFORE the run so the repeat rule can tell "freed pages
        # it had no budget to return" from "found nothing to free".
        free = self._free_bytes()
        output = tempfile.TemporaryFile(mode="w+")
        try:
            process = subprocess.Popen(command, stdout=output,
                                       stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL)
        except OSError as e:
            output.close()
            refuse(f"could not start the maintenance run: {e}", options)
            return
        row_id = self.conn.execute(
            "INSERT INTO link_maintenance (requested_at, options_json, outcome) "
            "VALUES (?, ?, 'running')",
            (now, json.dumps(options, sort_keys=True))).lastrowid
        self.conn.commit()
        self.maintenance = (process, output, row_id, clock(), size, free)
        if wait_s:
            self.maintenance_wait = {
                "command": command, "row_id": row_id, "why": "",
                "waited_from": clock(), "deadline": clock() + wait_s,
                "next_look": 0.0, "announced": False, "holding": False,
                "next_start": clock() + self.wait_retry_s}
        if below:
            self.maintenance_repeat = {
                "command": command, "row_id": row_id, "below": below,
                "runs": [], "pending": False, "next_start": 0.0}
        log(f"maintenance started at the server's request: {options}")

    def _record_maintenance(self, row_id, outcome, summary, *,
                            finished=True) -> None:
        """Best effort. The alert and the log line are the report; this
        row is the gateway's own copy, and a locked database must not cost
        the report."""
        try:
            self.conn.execute(
                "UPDATE link_maintenance SET outcome = ?, finished_at = ?, "
                "output = ? WHERE id = ?",
                (outcome, utc_now() if finished else None, summary, row_id))
            self.conn.commit()
        except sqlite3.Error as e:
            log(f"could not record maintenance outcome {outcome!r}: {e}")

    def _db_bytes(self) -> int:
        """The database file alone. What a run "gave back" is how much
        smaller this got: measured, not read out of the tool's wording."""
        try:
            return os.path.getsize(self.db_path)
        except OSError:
            return 0

    def _free_bytes(self) -> int:
        """Reclaimable pages sitting INSIDE the file, in bytes.

        The number that decides whether another run is worth starting, and
        this class did not read it. `examples/db_maintain.py` has had it
        since HANDOVER §15n; the server-driven path here kept the rule §15n
        replaced, so the two loops disagreed for two days and the one the
        server used was the broken one.

        Returns 0 on any trouble: this is the loop's bookkeeping, and a
        PRAGMA that will not answer must end the series quietly rather than
        raise out of a maintenance run that has already done its work.
        """
        conn = None
        try:
            conn = sqlite3.connect(self.db_path, timeout=5.0)
            free = conn.execute("PRAGMA freelist_count").fetchone()[0]
            page = conn.execute("PRAGMA page_size").fetchone()[0]
            return int(free) * int(page)
        except Exception:      # noqa: BLE001 - bookkeeping, never fatal
            return 0
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _start_again(self, command, row_id, now) -> str | None:
        """Start the tool for a request that already has its row. Returns
        why not, or None."""
        size = self._db_bytes()
        # Captured BEFORE the run so the repeat rule can tell "freed pages
        # it had no budget to return" from "found nothing to free".
        free = self._free_bytes()
        output = tempfile.TemporaryFile(mode="w+")
        try:
            process = subprocess.Popen(command, stdout=output,
                                       stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL)
        except OSError as e:
            output.close()
            return f"could not start the maintenance run: {e}"
        self.maintenance = (process, output, row_id, now, size, free)
        return None

    def _repeat_summary(self, repeat) -> str:
        runs = repeat["runs"]
        return (f"{len(runs)} run(s), {sum(runs) / 1e6:.1f} MB returned in "
                f"total ({', '.join(f'{r / 1e6:.1f}' for r in runs)})")

    def _pump_maintenance_repeat(self, clock) -> None:
        repeat = self.maintenance_repeat
        if (repeat is None or not repeat["pending"]
                or self.maintenance is not None):
            return
        now = clock()
        if now < repeat["next_start"]:
            return
        why = self._start_again(repeat["command"], repeat["row_id"], now)
        if why is not None:
            repeat["next_start"] = now + self.wait_retry_s
            return
        repeat["pending"] = False
        log(f"maintenance run {len(repeat['runs']) + 1} starting (repeat)")

    def _credits_read_zero(self) -> bool:
        """The client's own cheap look, used only to decide when to START
        the tool again. It is not the gate: the tool checks for itself,
        including how old the figure is, and its answer is the one that
        counts."""
        # None (not known for THIS machine, e.g. just after a swap) is not
        # zero, so maintenance waits for a reading taken here.
        return credits_on_this_machine(self.conn) == 0

    def _pump_maintenance_wait(self, clock) -> None:
        wait = self.maintenance_wait
        if (wait is None or not wait["holding"]
                or self.maintenance is not None):
            return
        now = clock()
        if now >= wait["deadline"]:
            minutes = (wait["deadline"] - wait["waited_from"]) / 60
            repeat, outcome = self.maintenance_repeat, "deferred"
            if repeat is not None and repeat["runs"]:
                # Runs already happened; the machine then took credits and
                # kept them. That is work done, cut short -- not a deferral.
                outcome = "done"
                summary = (f"{self._repeat_summary(repeat)} | stopped early: "
                           f"the machine held credits until the {minutes:.0f} "
                           f"min wait ran out. Last answer: {wait['why']}")[-1400:]
            else:
                summary = (f"waited {minutes:.0f} min and the machine was "
                           "never at zero credits; nothing was pruned or "
                           f"reclaimed. Last answer: {wait['why']}")[-1400:]
            self.maintenance_wait = self.maintenance_repeat = None
            log(f"maintenance {outcome}: {summary}")
            self.maintenance_report = (f"maintenance_{outcome}", summary)
            self._record_maintenance(wait["row_id"], outcome, summary)
            return
        if now < wait["next_look"] or now < wait["next_start"]:
            return
        wait["next_look"] = now + MAINTAIN_WAIT_LOOK_S
        try:
            zero = self._credits_read_zero()
        except sqlite3.Error:
            return                          # the poller has the lock; look again
        if not zero:
            return
        wait["next_start"] = now + self.wait_retry_s
        why = self._start_again(wait["command"], wait["row_id"], now)
        if why is not None:
            wait["why"] = why
            return
        wait["holding"] = False
        log("credits read zero: starting the maintenance run that was waiting")

    def pump_maintenance(self, *, clock=time.monotonic) -> None:
        """Collect a finished run and tell the server how it ended. Called
        every tick; does nothing while a run is still going."""
        if self.maintenance is not None:
            (process, output, row_id, started, size_before,
             free_before) = self.maintenance
            code = process.poll()
            if code is None and clock() - started > MAINTAIN_KILL_AFTER_S:
                process.kill()
                process.wait()
                code = "killed"
            if code is not None:
                output.seek(0)
                text = output.read()
                output.close()
                self.maintenance = None
                # The tool's own lines, minus its timestamps: what was
                # pruned, what was reclaimed, or why it stood down.
                lines = [line.split("] ", 1)[-1].strip()
                         for line in text.splitlines() if line.strip()]
                if code == "killed":
                    outcome = "failed"
                    lines.append(f"killed after {MAINTAIN_KILL_AFTER_S:.0f}s")
                elif code != 0:
                    outcome = "failed"
                    lines.append(f"exit status {code}")
                elif any(line.startswith("deferred:") for line in lines):
                    outcome = "deferred"
                else:
                    outcome = "done"
                summary = " | ".join(lines)[-1400:] or "(no output)"
                wait = self.maintenance_wait
                repeat = self.maintenance_repeat
                if (outcome == "done" and repeat is not None
                        and repeat["row_id"] == row_id):
                    gave = max(0, size_before - self._db_bytes())
                    free_after = self._free_bytes()
                    repeat["runs"].append(gave)
                    log(f"maintenance run {len(repeat['runs'])}: "
                        f"{gave / 1e6:.1f} MB returned, "
                        f"{free_after / 1e6:.1f} MB still reclaimable "
                        f"| {summary}")
                    # STOP ON WHAT IS LEFT, NOT ON THE LAST RUN'S PROGRESS.
                    #
                    # This read `gave >= repeat["below"]` alone, which ends
                    # the series precisely when there is most to do: a run
                    # that spends its whole --max-seconds budget pruning
                    # returns 0 MB and leaves every page it released sitting
                    # in the freelist. Measured on the operator's gateway,
                    # 2026-11-26: one run pruned 522,500 rows, returned
                    # 0.0 MB, left 27,194 free pages, and stopped. By
                    # 2026-11-28 the file was 318.3 MB with 186.9 MB
                    # reclaimable -- 59% of it -- and growing, because the
                    # server-driven path declined to reclaim it twice a day.
                    #
                    # examples/db_maintain.py has had the right rule since
                    # HANDOVER §15n and this loop kept the one §15n
                    # replaced. Operator, 2026-11-28, describing what he
                    # wanted: "deferred machine will be retried until 5MB is
                    # left" -- the threshold is a TARGET for what remains,
                    # not a gradient on progress.
                    #
                    # The progress test is what stops a database with
                    # auto_vacuum NONE, where no page can ever be returned,
                    # from running the full ten every cycle for nothing.
                    progress = gave > 0 or free_after > free_before
                    worth_another = (gave >= repeat["below"]
                                     or (free_after >= repeat["below"]
                                         and progress))
                    if (worth_another
                            and len(repeat["runs"]) < MAINTAIN_REPEAT_MAX_RUNS):
                        repeat["pending"] = True
                        repeat["next_start"] = clock() + MAINTAIN_REPEAT_PAUSE_S
                        outcome = None
                    else:
                        if not worth_another and free_after < repeat["below"]:
                            why = (f"only {free_after / 1e6:.1f} MB is "
                                   f"reclaimable, under the "
                                   f"{repeat['below'] / 1e6:.1f} MB target")
                        elif not worth_another:
                            why = (f"the last run returned "
                                   f"{gave / 1e6:.1f} MB and freed nothing "
                                   f"inside the file, so another would do "
                                   f"the same")
                        else:
                            why = "the run limit was reached"
                        summary = (f"{self._repeat_summary(repeat)}; stopped "
                                   f"because {why} | last run: {summary}")[-1400:]
                elif (outcome == "deferred" and repeat is not None
                        and repeat["runs"]
                        and not (wait is not None and clock() < wait["deadline"])):
                    outcome = "done"
                    summary = (f"{self._repeat_summary(repeat)} | stopped "
                               f"early: {summary}")[-1400:]
                elif outcome == "failed" and repeat is not None and repeat["runs"]:
                    summary = (f"{self._repeat_summary(repeat)} before this "
                               f"| {summary}")[-1400:]
                if outcome is None:
                    pass
                elif wait is not None and wait["row_id"] == row_id:
                    if outcome == "deferred" and clock() < wait["deadline"]:
                        wait["holding"] = True
                        # Not an ending. Hold the request, and say so ONCE:
                        # a server that asked and heard nothing for half an
                        # hour could not tell waiting from lost.
                        wait["why"] = summary
                        self._record_maintenance(row_id, "waiting", summary,
                                                 finished=False)
                        if wait["announced"]:
                            # Hardware, 2026-11-19: a run started from the
                            # wait and then nothing was ever printed. A
                            # second deferral was the one ending that said
                            # nothing anywhere. The server is still told
                            # once; this log is told every time.
                            log(f"maintenance still waiting: {summary}")
                        if not wait["announced"]:
                            wait["announced"] = True
                            left = (wait["deadline"] - clock()) / 60
                            note = (f"{summary} | holding the request for up "
                                    f"to {left:.0f} more min and starting it "
                                    "when credits read zero")[-1400:]
                            log(f"maintenance waiting: {note}")
                            self.maintenance_report = ("maintenance_waiting", note)
                        outcome = None
                if outcome is not None:
                    self.maintenance_wait = self.maintenance_repeat = None
                    # Said and queued BEFORE the row is written. The write
                    # can meet the poller's lock, and an outcome lost to
                    # that is a run nobody ever hears the end of.
                    log(f"maintenance {outcome}: {summary}")
                    self.maintenance_report = (f"maintenance_{outcome}", summary)
                    self._record_maintenance(row_id, outcome, summary)
        self._pump_maintenance_wait(clock)
        self._pump_maintenance_repeat(clock)
        if self.maintenance_report is not None and self.sock is not None:
            # Kept until it is actually sent. A run that finishes while the
            # link is down must still be reported when it comes back.
            if self.alert(*self.maintenance_report, quiet=True):
                self.maintenance_report = None

    def on_invite(self, payload: dict) -> None:
        if payload.get("time_sync") is not None:
            # BEFORE ANYTHING ELSE on this invitation: the server's clock
            # reading goes stale from the moment it was sent, and
            # checking a pool's signature below can take a while.
            self.on_time_sync(payload["time_sync"])
        if payload.get("pool_topup") is not None:
            self.on_pool(payload["pool_topup"], replace=False)
        if payload.get("replay") is not None:
            # BEFORE collecting events, so the rows it puts back are in
            # this very batch.
            self.on_replay(payload["replay"])
        if payload.get("maintain") is not None:
            self.on_maintain(payload["maintain"])
        if payload.get("session_params") is not None:
            self.on_session_params(payload["session_params"])
        try:
            max_events = max(0, min(int(payload.get("max_events", 0)), 1000))
        except (TypeError, ValueError):
            max_events = 0
        epochs = machine.read_epochs(self.conn)
        events, oversize = collect_events(self.conn, self.tables, max_events,
                                          epochs=epochs)
        for table, row_id, size in oversize:
            self.alert("event_too_large",
                       f"{table} id {row_id} is {size} bytes, over the "
                       f"{DRAIN_BYTE_BOUND}-byte drain bound; it cannot be sent")
        # The epochs these events name, in full, in the SAME frame. The
        # server must be able to say what machine a row belongs to from the
        # batch alone -- not from a heartbeat that may have described a
        # different cabinet by the time this backlog drains.
        named = {e.get("epoch_id") for e in events}
        # The link state in the SAME frame as the data, for the same reason
        # the epochs are. A PULL_INVITE is the moment the server is about to
        # ACT on these rows, so it must be able to say "this batch came from
        # a gateway whose cable was down" from the batch alone, without
        # correlating against a heartbeat that arrived at some other second.
        # It does NOT replace the heartbeat's copy: an invite only tells the
        # server what it thought to ask, and a gateway that has gone quiet
        # at 3am is exactly the case no pull ever reaches.
        self.send(MessageType.EVENT_BATCH,
                  {"invite_id": payload.get("invite_id"),
                   "db_instance_id": self.instance, "events": events,
                   "epochs": [e for e in epochs if e["id"] in named],
                   "sas_link": sas_link_status(self.conn)})

    def on_validation_response(self, payload: dict) -> None:
        """Write the server's answer into the poller's question -- and only
        if the poller is still waiting for it. A late answer to a query the
        poller already refused must not turn into a payment on the next
        ticket, which is what an unconditional UPDATE would allow."""
        try:
            query_id = int(payload["query_id"])
            decision = payload["decision"]
            if decision not in ("allow", "reject"):
                raise ValueError(f"decision {decision!r}")
            values = (decision, int(payload["transfer_code"]),
                      int(payload.get("amount_cents") or 0),
                      int(payload.get("restricted_expiration") or 0),
                      int(payload.get("pool_id") or 0),
                      str(payload.get("reason") or ""))
        except (KeyError, TypeError, ValueError) as e:
            self.alert("validation_response_invalid", f"{type(e).__name__}: {e}")
            return
        changed = self.conn.execute(
            "UPDATE validation_queries SET state = 'answered', answered_at = ?, "
            "decision = ?, transfer_code = ?, amount_cents = ?, "
            "restricted_expiration = ?, pool_id = ?, reason = ? "
            "WHERE id = ? AND state = 'pending'",
            (utc_now(),) + values + (query_id,)).rowcount
        self.conn.commit()
        if changed:
            log(f"ticket-in query {query_id} answered: {values[0]} "
                f"0x{values[1]:02X} {values[5]}")
        else:
            log(f"late VALIDATION_RESPONSE for query {query_id} ignored: the "
                "poller had already refused that ticket")

    def dispatch(self, got: frame.Frame) -> None:
        kind = got.message_type
        if kind == MessageType.PULL_INVITE:
            self.on_invite(got.payload)
        elif kind == MessageType.ACK:
            done = apply_ack(self.conn, got.payload.get("acks"),
                             self.instance, self.tables)
            if done:
                log(f"ACK: {done} row(s) marked synced")
        elif kind == MessageType.POOL_REPLACE:
            self.on_pool(got.payload, replace=True)
        elif kind == MessageType.VALIDATION_RESPONSE:
            self.on_validation_response(got.payload)
        elif kind == MessageType.AFT_TRANSFER:
            self.on_aft_transfer(got.payload)
        elif kind == MessageType.RESTART:
            self.on_restart(got.payload)
        elif kind == MessageType.GAMING_DAY:
            self.on_gaming_day(got.payload)
        elif kind == MessageType.UPDATE_OFFER:
            self.on_update_offer(got.payload)
        elif kind == MessageType.UPDATE_DATA:
            self.on_update_data(got.payload)
        elif kind == MessageType.ROTATE_KEY:
            self.on_rotate_key(got.payload)
        elif kind == MessageType.ROTATE_CONFIRM:
            pass      # its signature was the message; see _key_seen
        elif kind in UNSUPPORTED:
            self.alert("unsupported_message",
                       f"{UNSUPPORTED[kind]} is not implemented by this "
                       "gateway client; the request was not acted on")

    # -- gateway-initiated --

    def heartbeat(self) -> None:
        self.tables = drain_tables(self.conn, self.only_tables)
        if frozenset(self.tables) != self.indexed:
            ensure_drain_indexes(self.conn, self.tables)
            self.indexed = frozenset(self.tables)
        beat = build_heartbeat(self.conn, self.tables, self.db_path,
                               maintenance_timer=self.maintenance_timer)
        # An epoch id means nothing without the database it counts in: a
        # re-imaged gateway starts again from epoch 1.
        beat["db_instance_id"] = self.instance
        # Which release of its own code this gateway is running, so the
        # server can see every gateway's without asking. None on a plain
        # checkout, which has no VERSION file.
        beat["release"] = release.running_version(__file__)
        # And what that release's files actually ARE, as one digest, for
        # the server's `release audit` to hold against a record kept off
        # the server. Worked out once: the tree under a running client
        # does not change (an update restarts it).
        if self._release_digest is _UNSET:
            self._release_digest = release.running_digest(__file__)
        beat["release_digest"] = self._release_digest
        # The highest row id the server has acknowledged, per table. A
        # server that holds less than this has lost rows, and can say so.
        beat["acked"] = acked_high_water(self.conn, self.tables)
        self.send(MessageType.HEARTBEAT, beat)
        # AFTER the beat, not before: the heartbeat is the obligation and the
        # alert is the addition, so a refused alert must not cost the
        # liveness signal. The beat already carries the state this explains.
        self._alert_link_down_once(beat.get("sas_link"))

    def pump_queries(self) -> None:
        """Ticket-in: send what the poller asked, report how it ended."""
        try:
            pending = self.conn.execute(
                "SELECT id, validation_number, parsing_code, "
                "reported_amount_cents, asked_at FROM validation_queries "
                "WHERE state = 'pending' AND sent_at IS NULL ORDER BY id"
            ).fetchall()
            finished = self.conn.execute(
                "SELECT id, validation_number, completion_status, completed_at, "
                "decision, outcome FROM validation_queries "
                "WHERE completion_status IS NOT NULL AND result_sent_at IS NULL "
                "AND sent_at IS NOT NULL ORDER BY id").fetchall()
        except sqlite3.OperationalError:
            return      # the poller has not created the table: nothing asked
        for query_id, number, parsing, reported, asked_at in pending:
            self.send(MessageType.VALIDATION_QUERY,
                      {"query_id": query_id, "validation_number": number,
                       "parsing_code": parsing,
                       "reported_amount_cents": reported, "asked_at": asked_at})
            self.conn.execute("UPDATE validation_queries SET sent_at = ? "
                              "WHERE id = ?", (utc_now(), query_id))
            self.conn.commit()
            # One line per question, and one per answer below. A ticket the
            # poller refused for want of an answer used to leave NOTHING in
            # this log, so "did the question even leave the gateway" could
            # not be read off anything.
            log(f"ticket-in query {query_id} ...{str(number)[-6:]} sent "
                f"(asked {asked_at})")
        for query_id, number, status, completed_at, decision, outcome in finished:
            self.send(MessageType.REDEMPTION_RESULT,
                      {"query_id": query_id, "validation_number": number,
                       "machine_status": status, "completed_at": completed_at,
                       "gateway_outcome": outcome})
            self.conn.execute("UPDATE validation_queries SET result_sent_at = ? "
                              "WHERE id = ?", (utc_now(), query_id))
            self.conn.commit()

    def on_aft_transfer(self, payload: dict) -> None:
        """Hand a server AFT push to the poller. §8.3.

        THIS PROCESS CANNOT DO IT. One serial port, one master: the poller
        owns the line and is the only thing that may speak to the cabinet.
        So this takes the same route as a WfA pull -- a row in
        host_requests -- rather than inventing a second path to the wire.
        That also means the transfer happens BETWEEN exchanges, under the
        poller's existing AFT caps, instead of cutting into a poll.

        Refusing is the poller's job, not this one's: it is the process
        that knows whether --allow-server-aft was given, and the refusal
        belongs in the same row as the request so the reason survives.
        """
        try:
            amounts = {k: int(payload.get(f"{k}_cents") or 0)
                       for k in ("cashable", "restricted", "nonrestricted")}
        except (TypeError, ValueError):
            self.alert("aft_malformed", "AFT_TRANSFER with non-integer cents")
            return
        total = sum(amounts.values())
        if total <= 0 or any(v < 0 for v in amounts.values()):
            self.alert("aft_malformed",
                       f"AFT_TRANSFER with nothing to move ({amounts})")
            return
        transfer_id = str(payload.get("transfer_id") or "")[:64]
        try:
            self.conn.execute(
                "INSERT INTO host_requests (requested_at, kind, deadline_ms, "
                "state, request_json) VALUES (?, 'aft_push', ?, 'pending', ?)",
                (utc_now(), int(payload.get("deadline_ms") or 60000),
                 json.dumps({**amounts,
                             "pool_id": int(payload.get("pool_id") or 0),
                             "expiration": int(payload.get("expiration") or 0),
                             "transfer_id": transfer_id})))
            self.conn.commit()
        except sqlite3.Error as e:
            self.alert("aft_not_queued",
                       f"AFT_TRANSFER {transfer_id} could not be handed to "
                       f"the poller: {e}")
            return
        log(f"AFT_TRANSFER {transfer_id} handed to the poller: "
            + ", ".join(f"{v / 100:,.2f} {k}" for k, v in amounts.items() if v))

    # -- the loop --

    def serve(self, *, clock=time.monotonic) -> None:
        """Run one connection until it fails. Raises OSError/ConnectionError."""
        next_heartbeat = clock()
        # BELT AND BRACES BESIDE KEEPALIVE. Keepalive is the OS noticing a
        # dead peer; this is the application noticing a peer that is still
        # reachable but has stopped talking -- a server wedged, paused at
        # a debugger, or behind a NAT that keeps the socket alive. The
        # server invites roughly once a second, so two minutes of total
        # silence is not a slow link, it is a link that is finished.
        last_rx = clock()
        while True:
            now = clock()
            if now - last_rx > SERVER_SILENCE_TIMEOUT_S:
                raise ConnectionError(
                    f"nothing from the server in {now - last_rx:.0f}s "
                    f"(limit {SERVER_SILENCE_TIMEOUT_S:.0f}s); treating the "
                    "link as down and reconnecting")
            if now >= next_heartbeat:
                self.heartbeat()
                # Flat 15 s from the SCHEDULE, not from when this one
                # finished, so a slow drain cannot stretch the interval.
                next_heartbeat = max(next_heartbeat + HEARTBEAT_INTERVAL_S,
                                     now + 1.0)
            self.pump_queries()
            self.pump_maintenance()
            self.pump_update()
            readable, _, _ = select.select([self.sock], [], [], TICK_S)
            if readable:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise ConnectionError("the server closed the connection")
                last_rx = clock()
                if not self.buffer:
                    self.buffer_since = clock()
                self.buffer += chunk
                for got in self.frames():
                    self.dispatch(got)
                if self.key_just_rotated:
                    self.key_just_rotated = False
                    self.heartbeat()
                if not self.buffer:
                    self.buffer_since = None
            if (self.buffer and self.buffer_since is not None
                    and clock() - self.buffer_since > FRAME_COMPLETION_TIMEOUT_S):
                raise ConnectionError("frame-completion timeout: a partial "
                                      "frame sat unfinished")


def run(args) -> int:
    keyfile = Path(args.key_file) if args.key_file else default_keyfile(args.db)
    cfg = load_keyfile(keyfile)
    only = (frozenset(t.strip() for t in args.drain_tables.split(",") if t.strip())
            if args.drain_tables else None)
    conn = open_gateway_db(args.db, busy_timeout_ms=args.busy_timeout_ms)
    conn.execute("PRAGMA synchronous = FULL")
    ensure_link_schema(conn)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = "
                        "'validation_pool'").fetchone():
        log(f"NOTE: {args.db} has no validation_pool table yet -- the poller "
            "has never run against it. Heartbeats will be sent; a pool "
            "top-up will be refused until the poller has created the table.")
    # Before anything touches the sequence counters.
    _lock = claim_single_instance(args.db)          # noqa: F841 -- held
    link = Link(conn, cfg, args.db, only,
                maintenance_timer=getattr(args, "maintenance_timer",
                                          DEFAULT_MAINTENANCE_TIMER))
    link.wait_retry_s = float(getattr(args, "wait_retry_s",
                                      MAINTAIN_WAIT_RETRY_S))
    log(f"gateway client for {cfg['client_id']}, database {args.db} "
        f"(instance {link.instance}), server "
        f"{cfg['server_host']}:{cfg['server_port']}")
    delay = RECONNECT_MIN_S
    while True:
        try:
            link.sock = socket.create_connection(
                (cfg["server_host"], cfg["server_port"]), timeout=10)
            link.sock.settimeout(10)
            link.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            # So a pulled cable becomes an error in about a minute rather
            # than in the fifteen the kernel's retransmit budget allows.
            frame.enable_keepalive(link.sock)
            link.buffer.clear()
            ensure_link_schema(conn)       # the poller may have started since
            log("connected")
            delay = RECONNECT_MIN_S
            link.serve()
        except KeyboardInterrupt:
            log("stopped")
            return 0
        except (OSError, ConnectionError) as e:
            # §8.1 / design rule 5: silence is not a fault of the machine.
            # Nothing is disabled here; the poller keeps dispensing from
            # the pool it holds, and this just tries again.
            log(f"link down: {type(e).__name__}: {e}; retrying in {delay:.0f}s")
        except sqlite3.OperationalError as e:
            # A LOCKED DATABASE IS AS TRANSIENT AS A DROPPED SOCKET, and
            # until 2026-11-13 it was the only one of the two that killed
            # the process. On the lab gateway:
            #
            #   File ".../client.py", line 377, in frames
            #     set_counter(self.conn, "rx_seq_floor", got.seq)
            #   sqlite3.OperationalError: database is locked
            #
            # The client died mid-frame, the server logged WinError 64,
            # and two queued AFT pushes sat undelivered for seven minutes
            # with nothing on either side saying why. The handler above
            # has the right words for exactly this case -- the poller
            # keeps dispensing from the pool it holds, and this just
            # tries again -- and a lock got none of them.
            #
            # open_gateway_db() already sets WAL and a 30 s busy timeout,
            # so reaching here means a writer held the database longer
            # than that (a schema migration on the poller's restart is
            # the likely one) or two writers deadlocked in a way
            # busy_timeout cannot wait out. Neither is a reason to stop
            # being a gateway. Retried on the same backoff as a network
            # failure; if the database is genuinely broken rather than
            # busy, this logs it once per attempt rather than exiting
            # into a file nobody is tailing.
            # An exception mid-write leaves this connection inside a
            # transaction; the next attempt must not start in one.
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            log(f"database unavailable: {e}; retrying in {delay:.0f}s. The "
                "poller keeps dispensing from the pool it holds.")
        finally:
            if link.sock is not None:
                try:
                    link.sock.close()
                except OSError:
                    pass
                link.sock = None
        if args.once:
            return 1
        try:
            time.sleep(delay)
        except KeyboardInterrupt:
            log("stopped")
            return 0
        delay = min(delay * 2, RECONNECT_MAX_S)


def commission(args) -> int:
    """§10.5: the technician enters the key ON the device. Nothing here
    travels over the link being commissioned.

    AND NOTHING COMES FROM ARGV. --hmac-key was a required flag until
    2026-11-30, which put the secret in shell history and in the process
    table, where every user on the box can read it with `ps`. The
    docstring above has claimed §10.5 since the day it was written and
    the flag contradicted it.

    deploy/commission_machine.py already got this right, and
    tests/test_commission_machine.py has enforced it there for weeks:
    "Arguments are visible in the process table to every user on the box
    and land in shell history." The rule existed, was tested, and had
    been applied to one of the two commissioning tools.

    It broke exactly the way it was always going to: on 2026-11-29 the
    server printed a ready-to-paste command with a live key in it, and
    the key reached a chat -- past a warning printed twenty lines BELOW
    the command it was warning about.
    """
    # EVERY PATH CHECK BEFORE THE KEY IS ASKED FOR.
    #
    # Ordering, not tidiness: the key is sixty-four characters typed by
    # hand at a cabinet, and discovering the --db path was wrong AFTER
    # typing it means typing it again. Nothing below needs the key, so
    # nothing below should cost the technician one.
    #
    # THE PLACEHOLDER IS CAUGHT BY NAME. The server prints
    # /PATH/TO/POLLER.sqlite3 so that pasting the line unedited cannot
    # quietly succeed -- the previous placeholder, POLLER_DB.sqlite3, was
    # a valid filename and sqlite3 simply created it, empty, wherever the
    # technician happened to be standing. The client then ran against a
    # database the poller had never heard of, no validation query ever
    # reached the server, and nothing said why.
    #
    # Failing is not enough by itself: unedited, this ended in a
    # FileNotFoundError traceback on .linkkey.json, which tells a
    # technician nothing about what to substitute. Say it in a sentence.
    db_path = Path(args.db)
    if "/PATH/TO/" in str(args.db) or db_path.name in (
            "POLLER_DB.sqlite3", "POLLER.sqlite3"):
        print(f"{args.db} is the EXAMPLE path, not a real one. Replace it "
              "with the database your poller writes to -- the path after "
              "--db in /etc/systemd/system/nimasas-poller.service (on the "
              "lab gateway: /home/nima-sas/NimaSAS/gateway.sqlite3). The "
              "client and the poller must share one file.", file=sys.stderr)
        return 2
    if not db_path.parent.exists():
        print(f"{db_path.parent} does not exist, so {args.db} cannot be the "
              "poller's database. Use the path after --db in "
              "/etc/systemd/system/nimasas-poller.service.", file=sys.stderr)
        return 2
    if not db_path.exists():
        print(f"{args.db} does not exist. Commission the client against the "
              "database the POLLER ALREADY WRITES TO -- creating a new one "
              "here gives the client a file the poller has never heard of, "
              "and no ticket query will ever reach the server.",
              file=sys.stderr)
        return 2
    keyfile = Path(args.key_file) if args.key_file else default_keyfile(args.db)
    if keyfile.exists() and not args.force:
        print(f"{keyfile} already exists. A gateway holds one key; pass "
              "--force to replace it (the old key stops working the moment "
              "the server recommissions this client_id).", file=sys.stderr)
        return 2
    try:
        hmac_key = read_hmac_key(args)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    data = {"client_id": args.client_id, "hmac_key": hmac_key,
            "server_public_key": args.server_public_key.strip(),
            "server_host": args.server_host, "server_port": args.server_port}
    # Create it unreadable to anyone else BEFORE the key is written into it.
    fd = os.open(str(keyfile), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle, indent=2)
    load_keyfile(keyfile)                  # refuse to leave a bad one behind
    conn = open_gateway_db(args.db)
    ensure_link_schema(conn)
    # §10.3: "Recommissioning resets key and sequence state atomically on
    # both sides. Otherwise a recommissioned gateway starting from zero has
    # every frame rejected." The server reset its side when it minted the key.
    set_counter(conn, "tx_seq", 0)
    set_counter(conn, "rx_seq_floor", 0)
    conn.commit()
    print(f"commissioned {args.client_id}: key file {keyfile} (mode 0600), "
          f"sequence counters reset, database instance {db_instance_id(conn)}")
    return 0


def read_hmac_key(args) -> str:
    """The key, from a file, from stdin, or typed. NEVER from argv.

    Typed is the default and the one §10.5 describes. getpass() does not
    echo, so the key does not end up on a technician's screen either --
    which matters because the screen is what gets photographed.
    """
    if args.hmac_key_file:
        key = Path(args.hmac_key_file).read_text()
    elif args.hmac_key_stdin:
        key = sys.stdin.read()
    else:
        print("The server printed an HMAC key. Type it here -- it will not "
              "be echoed.")
        key = getpass.getpass("HMAC key (hex): ")
    key = key.strip()
    if not key:
        raise ValueError("no HMAC key given")
    try:
        raw = bytes.fromhex(key)
    except ValueError:
        raise ValueError(
            "the HMAC key must be hex. Check for a truncated paste: the "
            "server prints it as one unbroken string.") from None
    if len(raw) < 16:
        raise ValueError(
            f"the HMAC key is {len(raw)} bytes; at least 16 are required. "
            "A short key usually means part of the line was lost.")
    return key


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m gateway.client",
        description="The gateway's side of the server link (spec §10): "
        "heartbeat, drain, signed pool top-up and replacement, and the "
        "ticket-in validation query. Never opens the serial port.")
    sub = parser.add_subparsers(dest="command", required=True)

    c = sub.add_parser("commission", help="store this gateway's key material "
                       "(run once, with the values the server printed)")
    c.add_argument("--db", default="gateway.sqlite3")
    c.add_argument("--key-file", default=None,
                   help="default: the database path with .linkkey.json")
    c.add_argument("--client-id", required=True,
                   help="the floor position's stable identity, e.g. LAB-001")
    # NO --hmac-key. See read_hmac_key(): argv is readable by every user
    # on the box through `ps`, and it is kept in shell history for ever.
    c.add_argument("--hmac-key-file", default=None, metavar="PATH",
                   help="read the key from this file instead of typing it")
    c.add_argument("--hmac-key-stdin", action="store_true",
                   help="read the key from standard input instead of "
                        "typing it")
    c.add_argument("--server-public-key", required=True,
                   help="hex Ed25519 public key, from the server")
    c.add_argument("--server-host", required=True)
    c.add_argument("--server-port", type=int, default=5020)
    c.add_argument("--force", action="store_true")
    c.set_defaults(func=commission)

    r = sub.add_parser("run", help="connect and stay connected")
    r.add_argument("--db", default="gateway.sqlite3")
    r.add_argument("--key-file", default=None)
    r.add_argument("--drain-tables", default=None, metavar="A,B,...",
                   help="drain only these tables (default: every table with "
                   "a synced_at column). A lab database that has never been "
                   "drained can hold hundreds of thousands of machine_events "
                   "rows; naming the ticket tables here gets the money "
                   "records to the server without waiting behind them.")
    r.add_argument("--maintenance-timer", default=DEFAULT_MAINTENANCE_TIMER,
                   metavar="UNIT",
                   help="the systemd timer that maintains THIS database, "
                        "reported in the heartbeat so the server can see "
                        "gateways nobody enabled it on (default: "
                        "%(default)s). A floor unit has one and should not "
                        "set this. The lab box has two databases, so the "
                        "soak client passes nimasas-db-maintain-soak.timer. "
                        "The maintenance parameters are identical either "
                        "way; only the database and the unit name differ.")
    # For tests, which cannot wait out thirty real seconds to see what a
    # lock timeout does. Not a tuning knob: §6.1 fixes it at 30 s.
    r.add_argument("--busy-timeout-ms", type=int, default=30_000,
                   help=argparse.SUPPRESS)
    # Same reasoning as --busy-timeout-ms above: for the end-to-end test,
    # which drives real processes against a real clock and cannot wait out
    # ten real minutes. Not a tuning knob -- the operator's spec fixes it at
    # ten minutes, and the activity rule defers for ten minutes anyway, so
    # anything shorter on a real gateway cannot succeed.
    r.add_argument("--wait-retry-s", type=float, default=MAINTAIN_WAIT_RETRY_S,
                   help=argparse.SUPPRESS)
    r.add_argument("--once", action="store_true",
                   help="exit when the connection drops instead of retrying")
    r.set_defaults(func=run)
    return parser


def _safe_console() -> None:
    """A Windows console in a legacy code page cannot print every character
    in this program's own help text, and Python's answer to that is to
    raise in the middle of a log line. Replace what cannot be shown."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None) -> int:
    _safe_console()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
