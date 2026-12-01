#!/usr/bin/env python3
"""A STAND-IN for the server-side gateway service (spec §11) and for the
part of the CMS a gateway needs (§12.1, §12.2). Runs on a laptop.

    python -m gateway.service init
    python -m gateway.service commission LAB-001 --gateway-host-hint 192.168.1.10
    python -m gateway.service serve
    python -m gateway.service add-ticket 000000000000000001 --amount 25.00
    python -m gateway.service replace-pool LAB-001
    python -m gateway.service status

WHAT THIS IS FOR. The poller and the gateway client can only be proved
against something that speaks the other end of §10. RamSys has not built
that end yet, so this is the smallest honest version of it: enough to fill
a gateway's validation pool with signed batches, drain its events, and
answer ticket-in with the §12.2 state table and a real lease.

WHAT THIS IS NOT, and each of these is a decision rather than an omission:

  * It is not the CMS. Its "database" is one SQLite file, which needs
    nothing installed -- sqlite3 is part of Python. The real gateway
    service writes to the existing CMS database through that engine's own
    driver (§11); every table here is engine-neutral on purpose.
  * It mints validation numbers from a random generator. §11.2 says the
    real service uses "the existing validation-number scheme"; that scheme
    is RamSys's and is not reproduced here. Numbers minted by this program
    are LAB numbers.
  * It persists sequence counters on every frame. §10.3 batches them on
    the server because of write amplification at 127 heartbeats a second;
    with one gateway there is nothing to amplify.
  * It does not implement ON_DEMAND_PULL, ROTATE_KEY, REVOKE, DISABLE or
    ENABLE. Where §12.5 calls for an expedited pull it sends an immediate
    PULL_INVITE instead, which has the same effect when the link is up and
    none when it is down.
  * It signs with gateway/ed25519.py, which is not constant-time. The
    private key of a production service belongs in a restricted store or
    an HSM (§7.3, §16) and should be used through a vetted library.

It is, however, the same wire contract byte for byte, and it runs
unchanged on Windows and Linux: standard library only, no signals, no
fork, no path assumptions.

Requires Python 3.10 or newer (the same floor as the poller).
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 10):          # must run before anything 3.10-only
    sys.exit("gateway.service needs Python 3.10 or newer; this is Python "
             "%d.%d. Install a current Python alongside the old one (it does "
             "not have to replace it) and run this with that interpreter."
             % sys.version_info[:2])

import argparse
import asyncio
import base64
import datetime
import getpass
import hashlib
import json
import os
import secrets
import socket
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gateway import ed25519, frame, machine, release, rotation
from gateway.frame import MessageType
from gateway.pool import (MAX_BATCH_NUMBERS, NUMBER_DIGITS, join_number,
                          sign_batch)

# --- §15 starting values ---------------------------------------------------
# THE INITIAL POOL, not a cap (pool spec change 2026-11-12, rule 2): "Each
# gateway starts with 50 numbers. There is no cap." This is only the DEFAULT
# for a gateway nobody has sized; the size that is used is per gateway, in
# gateways.pool_size, because one module constant silently turned a
# 200-number pool into a 50-number one on first contact.
POOL_CAPACITY = 50
# Rule 5: a low-water refill is max(15, used_24h).
MIN_REFILL = 15
# Rule 6: the SERVER rotates at 35 hours; the gateway's own alert fires at
# 36 and then means one thing -- this gateway missed its rotation. The hour
# between them is the operator's margin and holds only while the sweep
# below runs every 5-15 minutes (open item 5). Do not change one without
# the other.
POOL_ROTATION_HOURS = 35.0
POOL_AGE_ALERT_HOURS = 36.0
ROTATION_SWEEP_S = 300.0

# SERVER-SIDE AUTOMATED MAINTENANCE (A55). Off unless `serve` is given
# --auto-maintain-after.
#
# How often the server LOOKS. One gateway is queued per sweep, which is the
# whole staggering mechanism: a floor of twenty machines spreads over five
# hours without hashing client ids or jittering a clock, and a single
# gateway is maintained as promptly as it would have been anyway.
MAINTENANCE_SWEEP_S = 900.0
# The DEFAULT hours since a gateway last completed a run before the server
# queues one. The gateway's own timer fires every twelve hours (03:45 and
# 15:45), so eighteen leaves the local timer to win normally and has the
# server step in only where the timer is absent, stopped, or has been
# deferring. A server that competed with the timer would double the work
# and halve the clarity of who did what.
DEFAULT_AUTO_MAINTAIN_AFTER_H = 18.0
# What the server asks for. Three of the four match
# deploy/nimasas-db-maintain.service, so a server-driven run and a
# timer-driven run are the same job and "last completed 3h ago" means one
# thing whoever drove it.
#
# THE FOURTH IS DELIBERATELY DIFFERENT, and the first draft of this claimed
# otherwise. The timer passes no --wait-for-zero: it attempts once and, if
# the machine holds credits, gives up and tries again in twelve hours. That
# is right for a timer. It is wrong here, because the server only fires at
# all once DEFAULT_AUTO_MAINTAIN_AFTER_H has already passed -- and the
# commonest reason a gateway gets that overdue is credits sitting on the
# machine. Observed 2026-11-26/27: repeated maintenance_deferred, then 26.4
# hours with nothing pruned, because the cabinet was parked. A run that
# attempts once would fail for exactly the reason the timer already failed.
#
# So the server holds the request for up to thirty minutes and starts it
# when credits read zero, which is what the operator himself sent by hand
# on 2026-11-26 (command 34: wait_for_zero_s 1800) and what finally worked.
AUTO_MAINTAIN_OPTIONS = {
    "prune_acked": True,
    "require_zero_credits": True,
    "repeat_min_freed_bytes": 7_000_000,
    "wait_for_zero_s": 1800,
}
DRAIN_MAX_EVENTS = 25
LEASE_DURATION_S = 45.0            # must exceed the EGM's own ~30 s return
REJECT_CYCLE_THRESHOLD = 3
REJECT_CYCLE_WINDOW_S = 180.0
LIABILITY_WINDOW_DAYS = 15
AUTH_TIMEOUT_S = 10.0              # §10.1; "pending lab"
FRAME_COMPLETION_TIMEOUT_S = 10.0
MAX_UNAUTHENTICATED = 8            # §10.6 item 2; "pending lab"
INVITE_TIMEOUT_S = 30.0
# A gateway that reports rows waiting while this server receives NONE from
# it, for this long, has a stalled drain. Five minutes is twenty heartbeats
# and three hundred invitations: a healthy drain delivers within a second
# or two of each, and a backlog being worked through is delivering, so
# neither comes near it. Short enough to be told the same morning.
DRAIN_STALL_S = 300.0
# A key a person typed is exposed from the moment it is shown. It is good
# for half an hour, and only for replacing itself.
PROVISIONAL_KEY_TTL_S = 1800.0
# How long the server holds a derived key the gateway has not yet used.
ROTATION_TTL_S = 120.0
# How often an idle gateway is invited to drain. §12.2 expects a ticket
# printed at one machine to be known to the server "in under a second" when
# it is inserted at another; the heartbeat alone (15 s) cannot give that.
# ONE second is a single-gateway lab value: across 1,500 gateways it would
# be 1,500 invitations a second, and the real service must pace invitations
# from the queue_depth each heartbeat reports (§10.4, §11.4).
DRAIN_INVITE_INTERVAL_S = 1.0
MISSED_HEARTBEATS = 15             # §15: about 4 minutes
DEFAULT_PORT = 5020
DEFAULT_SYSTEM_ID = 1

# --- Table 15.12a: what the host tells the machine -------------------------
ALLOW_CODES = {"cashable": 0x00, "restricted": 0x01, "nonrestricted": 0x02}
# §9.4: "Display what the customer can act on; refuse neutrally and log the
# specific code for everything else." The EGM renders its own text from the
# code, so the CODE is the message. Specific where the customer can act:
REJECT_EXPIRED = 0x85
REJECT_TRY_AGAIN = 0x86            # "validation information not available"
REJECT_AMOUNT_MISMATCH = 0x87
# ...and neutral for everything §9.4 lists as neutral. "Already redeemed"
# (0x84) and "not in system" (0x82) exist in the table and are deliberately
# NOT sent: the first implies fraud before a human has looked, the second
# has innocent causes. The specific reason goes in the log, never on the
# glass.
REJECT_NEUTRAL = 0x80

# Table 15.13c validation types, as recorded in ticket_out_history. Only
# the first four are tickets a machine may take back.
REDEEMABLE_TYPES = {0x00: "cashable", 0x01: "restricted",
                    0x02: "cashable", 0x03: "restricted"}
CAGE_ONLY_TYPES = {0x10: "handpay receipt (cancelled credits)",
                   0x20: "handpay receipt (jackpot)"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);

-- §10.5: "One machine, one gateway is a database constraint, not a
-- workflow convention." client_id is the key; recommissioning replaces the
-- HMAC key and resets both sequence counters in one statement.
CREATE TABLE IF NOT EXISTS gateways (
    client_id TEXT PRIMARY KEY,
    hmac_key TEXT NOT NULL,
    tx_seq INTEGER NOT NULL DEFAULT 0,
    rx_seq_floor INTEGER NOT NULL DEFAULT 0,
    commissioned_at TEXT NOT NULL,
    last_seen_at TEXT,
    last_source TEXT,
    last_heartbeat TEXT,
    reported_epoch INTEGER,
    reported_batch TEXT,
    -- What a full issue gives this gateway: its first pool, and every
    -- rotation. NULL means "nobody sized it", which is the default of 50.
    pool_size INTEGER
);

-- Every batch ever built for a gateway, kept so that a mismatch reported
-- in a heartbeat is answered by re-sending the IDENTICAL batch (§11.2),
-- never by minting another.
CREATE TABLE IF NOT EXISTS pool_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id TEXT NOT NULL,
    pool_epoch INTEGER NOT NULL,
    batch_uuid TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,              -- 'topup' | 'replace'
    batch_json TEXT NOT NULL,        -- the signed sub-object, exactly as sent
    created_at TEXT NOT NULL,
    sent_at TEXT,
    acknowledged_at TEXT,
    UNIQUE (client_id, pool_epoch)
);

-- §7.1: "numbers issued to a gateway are unique fleet-wide." The PRIMARY
-- KEY is that rule; a second issue of any number fails here, in the
-- database, whatever the code above it believes.
CREATE TABLE IF NOT EXISTS issued_numbers (
    validation_number TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    pool_epoch INTEGER NOT NULL,
    batch_uuid TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    misses INTEGER NOT NULL DEFAULT 0   -- ticket-in queries with no detail yet
);

-- §12.1. Validity is a lookup HERE, never in a pool (§7.1, §12.2).
CREATE TABLE IF NOT EXISTS tickets (
    validation_number TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    amount_cents INTEGER,
    kind TEXT NOT NULL DEFAULT 'cashable',
    pool_id INTEGER NOT NULL DEFAULT 0,
    restricted_expiration INTEGER NOT NULL DEFAULT 0,
    cage_only INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,            -- 'egm' | 'cashdesk'
    issuing_client_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    lease_client_id TEXT,
    lease_query_id INTEGER,
    redeemed_by TEXT,
    note TEXT
);

-- WHICH MACHINE. A gateway's own record of every cabinet it has been
-- attached to, mirrored here: one row per machine epoch per gateway
-- database. A lab gateway carried between cabinets drains them all under
-- one client_id, and this is what tells them apart. `ended_at` is filled
-- in when the gateway reports the epoch closed, so the row is upserted,
-- not inserted once.
CREATE TABLE IF NOT EXISTS machine_epochs (
    db_instance_id TEXT NOT NULL,
    epoch_id INTEGER NOT NULL,
    client_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    reason TEXT,
    serial_number TEXT,
    asset_number INTEGER,
    sas_version TEXT,
    first_reported_at TEXT NOT NULL,
    PRIMARY KEY (db_instance_id, epoch_id)
);

-- §11.1: idempotent upsert keyed on the row identity. A batch re-sent
-- after a missed ACK lands on the same primary key and changes nothing.
CREATE TABLE IF NOT EXISTS ingest (
    db_instance_id TEXT NOT NULL,
    table_name TEXT NOT NULL,
    row_id INTEGER NOT NULL,
    client_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    row_json TEXT NOT NULL,
    PRIMARY KEY (db_instance_id, table_name, row_id)
);

CREATE TABLE IF NOT EXISTS validation_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    client_id TEXT NOT NULL,
    query_id INTEGER,
    validation_number TEXT,
    decision TEXT,
    transfer_code INTEGER,
    reason TEXT,
    amount_cents INTEGER,
    result_status INTEGER,
    result_at TEXT
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    origin TEXT NOT NULL,            -- 'server' | 'gateway'
    client_id TEXT,
    kind TEXT NOT NULL,
    detail TEXT
);

-- Operator commands for a RUNNING service, as rows. The same reasoning as
-- the gateway's host_requests: durable, auditable, and it needs no second
-- listening port on the server.
CREATE TABLE IF NOT EXISTS ticket_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    validation_number TEXT NOT NULL,
    action TEXT NOT NULL,            -- 'add' | 'edit'
    actor TEXT NOT NULL,             -- a person, not a process
    reason TEXT NOT NULL,            -- why; required, and that is the point
    field TEXT,                      -- NULL for 'add'
    old_value TEXT,
    new_value TEXT,
    host TEXT                        -- where the change was typed
);
-- "every change to this number" and "every re-valuation this week" are the
-- two questions an audit gets asked. One index each.
CREATE INDEX IF NOT EXISTS idx_ticket_audit_number
    ON ticket_audit (validation_number, id);
CREATE INDEX IF NOT EXISTS idx_ticket_audit_at
    ON ticket_audit (at);

-- Releases of the gateway's code that this server can hand to a gateway
-- (gateway/release.py). The archive itself, the statement about it, and
-- the signature on that statement.
CREATE TABLE IF NOT EXISTS releases (
    version TEXT PRIMARY KEY,
    added_at TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    signature TEXT NOT NULL,
    source TEXT,
    data BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    client_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    detail TEXT
);
"""


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def log(message: str) -> None:
    print(f"[{utc_now()}] {message}", flush=True)


def _backfill_redeemed_at(conn) -> None:
    """Fill redeemed_at for tickets already settled before the column
    existed, from the completion rows in `ingest`.

    Runs ONCE, from the migration that adds the column. Without it every
    ticket recovered by the 2026-11-28 replay would carry no redemption
    time at all -- and those are exactly the ones the operator needs a
    time for, because they are the ones a disaster recovery produced.
    """
    rows = conn.execute(
        "SELECT row_json FROM ingest WHERE table_name = "
        "'ticket_in_completions'").fetchall()
    settled: dict[str, str] = {}
    for (row_json,) in rows:
        try:
            row = json.loads(row_json)
            status = int(row["machine_status"])
        except (KeyError, TypeError, ValueError):
            continue
        if status >> 5 != 0b000:
            continue                      # not a positive completion
        number = Service._bcd_digits(row.get("validation_data_hex") or "")
        at = row.get("captured_at")
        if number and at:
            # Earliest wins: a ticket re-read by a second gateway
            # database should keep the time the machine first took it.
            if number not in settled or at < settled[number]:
                settled[number] = at
    if not settled:
        return
    filled = 0
    for number, at in settled.items():
        filled += conn.execute(
            "UPDATE tickets SET redeemed_at = ? WHERE validation_number = ? "
            "AND state = 'Redeemed' AND redeemed_at IS NULL",
            (at, number)).rowcount
    if filled:
        log(f"migrated: redeemed_at filled on {filled} already-settled "
            "ticket(s) from their drained completion rows")


def open_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    # §10.4: an ACK only after a DURABLE commit. FULL is what makes the
    # commit durable; NORMAL in WAL mode can lose the last transactions on
    # power loss, and an ACK for a row that then vanished is the one
    # failure the drain model cannot recover from.
    conn.execute("PRAGMA synchronous = FULL")
    conn.executescript(SCHEMA)
    # Machine identity, added 2026-11-13. NULL in these columns is a
    # statement -- "this row arrived before the gateway said which machine"
    # -- and `attribute` fills in what the epochs can settle afterwards.
    #
    # EPOCH REFERENCES ONLY -- never a copy of the asset or serial. The
    # name is on machine_epochs and is read from there every time, so a
    # cabinet named after a RAM clear, or a mistyped asset corrected on
    # the gateway, changes one row here and every report follows.
    for table, columns in (
            ("ingest", ("epoch_id INTEGER",)),
            ("tickets", ("issuing_db_instance_id TEXT",
                         "issuing_epoch_id INTEGER",
                         "redeemed_db_instance_id TEXT",
                         "redeemed_epoch_id INTEGER")),
            ("validation_log", ("db_instance_id TEXT", "epoch_id INTEGER")),
            ("tickets", ("redeemed_at TEXT",)),
            ("gateways", ("aft_daily_cents INTEGER",)),
            ("gateways", ("machine_json TEXT",
                          "last_queue_depth INTEGER",
                          "last_money_depth INTEGER",
                          "last_depth_at TEXT")),
            ("gateways", ("revoked_at TEXT", "revoked_reason TEXT")),
            # Taken out of service by a person. Not a fault and not an
            # alert: the server stops expecting it. Only `commission`
            # brings it back.
            ("gateways", ("retired_at TEXT", "retired_reason TEXT")),
            # Key rotation by exchange (gateway/rotation.py). key_state is
            # 'provisional' while the key a person typed is still the
            # current one, NULL otherwise. next_key is the derived key,
            # held beside the current one until the gateway is seen to
            # use it.
            ("gateways", ("key_state TEXT", "provisional_until TEXT",
                          "next_key TEXT", "rotation_id TEXT",
                          "rotation_started_at TEXT")),
            # The cabinet this gateway was commissioned onto: the last
            # non-blank serial it reported since its key was minted.
            ("gateways", ("bound_serial TEXT",)),
            # One move, authorised by a person at the server, until this
            # time. See Service.take_move_authorisation.
            ("gateways", ("move_allowed_until TEXT",))):
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for column in columns:
            if column.split()[0] not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
                if column.startswith("redeemed_at"):
                    _backfill_redeemed_at(conn)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ingest_epoch "
                 "ON ingest (db_instance_id, epoch_id, table_name)")
    # THE MACHINES ON THIS FLOOR (2026-11-30). Its own table, and written
    # only by acts a person stands behind: a gateway's first report after
    # being commissioned, a move authorised with `expect-move`, or
    # `known-machines --add`. NEVER derived from machine_epochs at run
    # time: those arrive in event batches from the gateway itself, so a
    # stolen gateway on a strange cabinet could make the cabinet "known"
    # simply by reporting it, a few seconds before the heartbeat that
    # ought to cost it its key.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS known_machines ("
        "serial_number TEXT PRIMARY KEY, first_known_at TEXT NOT NULL, "
        "how TEXT NOT NULL, client_id TEXT)")
    if conn.execute("SELECT 1 FROM known_machines LIMIT 1").fetchone() is None:
        # Once, for a database that predates the table: every cabinet a
        # gateway has already been on was put there by the people running
        # this floor. After this the table is never empty again unless
        # the floor is.
        now = utc_now()
        for serial, client_id in conn.execute(
                "SELECT serial_number, MIN(client_id) FROM machine_epochs "
                "WHERE serial_number IS NOT NULL GROUP BY serial_number"
        ).fetchall():
            if serial.strip().strip("0"):
                conn.execute(
                    "INSERT OR IGNORE INTO known_machines VALUES (?, ?, ?, ?)",
                    (serial.strip(), now, "already on record", client_id))
        conn.commit()
    # A stand-in database created before 2026-11-12 has no pool_size.
    if "pool_size" not in {r[1] for r in conn.execute("PRAGMA table_info(gateways)")}:
        conn.execute("ALTER TABLE gateways ADD COLUMN pool_size INTEGER")
    # Rule 1: unique on the 16-DIGIT part too, "so a different system ID
    # cannot recreate a lookalike". The primary key is the 18 digits, and
    # --system-id can differ between two runs of this program.
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_issued_numbers_16 "
                 "ON issued_numbers (substr(validation_number, 3))")
    conn.commit()
    return conn


def signing_key_path(db: str) -> Path:
    return Path(db).with_suffix(".pool-signing.key")


def load_seed(db: str) -> bytes:
    path = signing_key_path(db)
    try:
        seed = bytes.fromhex(path.read_text().strip())
    except (OSError, ValueError) as e:
        raise SystemExit(f"cannot read the pool signing key {path}: {e}\n"
                         "  Run `python -m gateway.service init` first.")
    if len(seed) != ed25519.SEED_BYTES:
        raise SystemExit(f"{path} is not a {ed25519.SEED_BYTES}-byte seed")
    return seed


def normalise_number(text: str) -> str:
    """Accept '00-0000-0000-0000-0001' or 18 bare digits."""
    digits = "".join(ch for ch in str(text) if ch.isdigit())
    if len(digits) != NUMBER_DIGITS:
        raise ValueError(f"a validation number is {NUMBER_DIGITS} digits; "
                         f"{text!r} has {len(digits)}")
    return digits


class Service:
    """All state that outlives one connection. Synchronous and free of
    sockets, so every rule in it can be tested without a network."""

    def __init__(self, conn: sqlite3.Connection, seed: bytes, *,
                 system_id: int = DEFAULT_SYSTEM_ID, clock=time.monotonic,
                 lease_s: float = LEASE_DURATION_S,
                 pool_capacity: int = POOL_CAPACITY, now_fn=None):
        self.conn, self.seed, self.clock = conn, seed, clock
        self.system_id, self.lease_s = system_id, lease_s
        # The default for a gateway with no pool_size of its own.
        self.pool_capacity = pool_capacity
        # Wall clock, for batch ages. NOT self.clock: a rotation is due 35
        # hours after a batch was minted whether or not this process was
        # running for all of them, and a monotonic clock restarts with it.
        self.now_fn = now_fn or (
            lambda: datetime.datetime.now(datetime.timezone.utc))
        self.no_used_24h_noted: set[str] = set()
        self.missed_rotation_alerted: dict[str, float] = {}
        # Two gateways, one cabinet: client_id -> (serial, since on
        # self.clock, since as text); when each gateway's last heartbeat
        # came; and when each pair was first SUSPECTED of sharing one.
        self.claims: dict[str, tuple] = {}
        # Key rotations in flight: client_id -> (rotation_id, the server's
        # one-time private half, its public half). Memory only, by design.
        self.rotations: dict[str, tuple] = {}
        self.retired_knocks: dict[str, float] = {}
        self.beat_at: dict[str, float] = {}
        self.suspected: dict[frozenset, float] = {}
        self.replay_alerted: set[tuple] = set()
        # client_id -> rows this server has committed from it in this run,
        # and for the stall check: (that count when it last moved, when
        # rows were first seen waiting with none arriving, alerted yet?,
        # when the last heartbeat came).
        self.rows_received: dict[str, int] = {}
        self.drain_progress: dict[str, tuple] = {}
        self.sas_link_seen: dict[str, str | None] = {}
        self._jump_send_sequences()
        self.public_key = ed25519.public_key(seed)
        # number -> monotonic deadline. §12.2: "Lease timing runs on the
        # monotonic clock; a server restart re-arms a fresh lease for every
        # Pending ticket."
        self.leases: dict[str, float] = {}
        for (number,) in conn.execute(
                "SELECT validation_number FROM tickets WHERE state = 'Pending'"):
            self.leases[number] = clock() + lease_s
        self.rejects: dict[tuple[str, str], list[float]] = {}

    # -- small helpers --

    def alert(self, kind: str, detail: str, client_id: str | None = None,
              origin: str = "server") -> None:
        log(f"ALERT [{origin}{'/' + client_id if client_id else ''}] "
            f"{kind}: {detail}")
        self.conn.execute(
            "INSERT INTO alerts (at, origin, client_id, kind, detail) "
            "VALUES (?, ?, ?, ?, ?)", (utc_now(), origin, client_id, kind, detail))
        self.conn.commit()

    def key_for(self, client_id: str) -> bytes | None:
        row = self.conn.execute("SELECT hmac_key FROM gateways WHERE client_id = ?",
                                (client_id,)).fetchone()
        # An EMPTY key is a revoked one. It must read as "no key", never as
        # the zero-length key, which HMAC accepts and anyone can compute.
        return bytes.fromhex(row[0]) if row and row[0] else None

    def revoke_key(self, client_id: str, reason: str) -> None:
        """Remove a gateway's key. Nothing it sends is accepted afterwards,
        and nothing brings it back but `commission`, which mints a new key
        a person must carry to the gateway. The row, its pool history and
        everything it ever sent are kept: this ends a credential, it does
        not rewrite a record."""
        self.conn.execute(
            "UPDATE gateways SET hmac_key = '', revoked_at = ?, "
            "revoked_reason = ? WHERE client_id = ?",
            (utc_now(), reason, client_id))
        self.conn.commit()
        self.claims.pop(client_id, None)
        self.alert("key_revoked", f"{reason}. This gateway can no longer "
                   "connect. `commission` it again to give it a new key.",
                   client_id)

    def rx_floor(self, client_id: str) -> int:
        row = self.conn.execute(
            "SELECT rx_seq_floor FROM gateways WHERE client_id = ?",
            (client_id,)).fetchone()
        return row[0] if row else 0

    def accept_seq(self, client_id: str, seq: int, source: str) -> None:
        self.conn.execute(
            "UPDATE gateways SET rx_seq_floor = ?, last_seen_at = ?, "
            "last_source = ? WHERE client_id = ?",
            (seq, utc_now(), source, client_id))
        self.conn.commit()

    def encode(self, client_id: str, message_type: int, payload: dict) -> bytes:
        self.conn.execute("UPDATE gateways SET tx_seq = tx_seq + 1 "
                          "WHERE client_id = ?", (client_id,))
        seq = self.conn.execute("SELECT tx_seq FROM gateways WHERE client_id = ?",
                                (client_id,)).fetchone()[0]
        self.conn.commit()
        return frame.encode(client_id=client_id, message_type=message_type,
                            seq=seq, payload=payload,
                            key=self.send_key(client_id))

    # -- commissioning (§10.5) --

    def commission(self, client_id: str, provisional: bool = False) -> str:
        """Mint a FRESH key and reset both counters, in one statement. The
        old key -- and any clone of it -- stops working at that instant.

        `provisional` is what the commissioning COMMAND asks for: the key
        is about to be read by a person and typed at a cabinet, so it is
        good for one thing, replacing itself, and only for
        PROVISIONAL_KEY_TTL_S. See gateway/rotation.py.
        """
        frame.encode_client_id(client_id)
        key = secrets.token_hex(32)
        self.rotations.pop(client_id, None)
        until = ((self.now_fn() + datetime.timedelta(
            seconds=PROVISIONAL_KEY_TTL_S)).isoformat() if provisional else None)
        self.conn.execute(
            "INSERT INTO gateways (client_id, hmac_key, commissioned_at, "
            "key_state, provisional_until) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(client_id) DO UPDATE SET "
            "hmac_key = excluded.hmac_key, tx_seq = 0, rx_seq_floor = 0, "
            "commissioned_at = excluded.commissioned_at, "
            "key_state = excluded.key_state, "
            "provisional_until = excluded.provisional_until, "
            "next_key = NULL, rotation_id = NULL, rotation_started_at = NULL, "
            "revoked_at = NULL, revoked_reason = NULL, "
            "retired_at = NULL, retired_reason = NULL, "
            # Commissioning is the act that puts a gateway on a cabinet,
            # so it forgets the last one. Whatever machine the gateway
            # reports first with the new key is the one it is bound to.
            "machine_json = NULL, bound_serial = NULL, "
            "move_allowed_until = NULL",
            (client_id, key, utc_now(),
             "provisional" if provisional else None, until))
        self.conn.commit()
        return key

    # -- releases of the gateway's code (gateway/release.py) --

    def add_release(self, version: str, data: bytes, source: str = "") -> dict:
        """Sign an archive and keep it. Raises ReleaseError if it is not a
        release, and ValueError if that version is already held with
        different bytes: a version names one set of bytes for ever, or
        "which code is on gateway 12" stops having an answer."""
        manifest = release.sign(self.seed, version, data)
        held = self.release_manifest(version)
        if held is not None:
            if held["sha256"] != manifest["sha256"]:
                raise ValueError(
                    f"release {version} is already held with different "
                    "contents. Give the new one another name.")
            return held
        self.conn.execute(
            "INSERT INTO releases VALUES (?, ?, ?, ?, ?, ?, ?)",
            (version, utc_now(), manifest["size"], manifest["sha256"],
             manifest["signature"], source, data))
        self.conn.commit()
        return manifest

    def release_manifest(self, version: str) -> dict | None:
        row = self.conn.execute(
            "SELECT version, size, sha256, signature FROM releases "
            "WHERE version = ?", (version,)).fetchone()
        return dict(zip(("version", "size", "sha256", "signature"), row)) \
            if row else None

    def release_piece(self, version, offset, limit: int = 48 * 1024):
        """One piece of an archive, or None if there is no such piece.
        SQLite reads the slice; the whole archive is never loaded to
        serve 48 KiB of it."""
        if (isinstance(offset, bool) or not isinstance(offset, int)
                or offset < 0 or not isinstance(version, str)):
            return None
        row = self.conn.execute(
            "SELECT substr(data, ?, ?), size FROM releases WHERE version = ?",
            (offset + 1, limit, version)).fetchone()
        if row is None or offset >= row[1]:
            return None
        return bytes(row[0])

    # -- taking a gateway out of service --

    def note_retired_knock(self, client_id: str, source: str) -> None:
        last = self.retired_knocks.get(client_id)
        if last is None or self.clock() - last >= 3600.0:
            self.retired_knocks[client_id] = self.clock()
            log(f"{client_id} is RETIRED and is still trying to connect "
                f"(from {source}). Refused; said once an hour. Switch it "
                "off, or `commission` it if it is meant to be in service.")

    def is_retired(self, client_id: str) -> bool:
        row = self.conn.execute("SELECT retired_at FROM gateways "
                                "WHERE client_id = ?", (client_id,)).fetchone()
        return bool(row and row[0])

    def retire(self, client_id: str, reason: str) -> None:
        """A person says this gateway is out of service.

        The difference from a removed key is what the server EXPECTS
        afterwards. A gateway whose key was removed is a problem somebody
        has to deal with, and the server keeps saying so. A retired one is
        a decision: its hourly "rotation missed" stops, it is left out of
        "may the floor open?", and it is listed apart. Operator,
        2026-12-01, after gateway 246 had been unplugged for a day and
        246-SOAK for two and both were alerting every hour.

        Its key is removed, so the box cannot come back by being plugged
        in; `commission` is the only way, and it clears this.

        WHAT IS NOT TOUCHED: every record it sent, and its pool history.
        A ticket it printed AND REPORTED is redeemed exactly as before.

        WHAT A NUMBER IN ITS POOL IS WORTH, said carefully because this
        was written wrongly at first. Operator, 2026-12-01: "An
        unacknowledged ticket never can become redeemable. No matter if
        the ticket was really in the validation pool, unless we have a
        proof that the ticket was printed on the EGM, its status is
        unknown." That is what `validate` does and always did: a number
        this server issued, with no ticket record behind it, is answered
        "try again" and never "allow". Being in the pool recognises a
        number; only the printed-ticket record from the machine makes it
        money. So the numbers a retired gateway never reported are left
        in the issued list, where they are recognised and refused, and
        not deleted, where the same ticket would read as a forgery.
        """
        self.conn.execute(
            "UPDATE gateways SET retired_at = ?, retired_reason = ?, "
            "hmac_key = '', next_key = NULL, key_state = NULL, "
            "provisional_until = NULL, move_allowed_until = NULL "
            "WHERE client_id = ?", (utc_now(), reason, client_id))
        self.conn.commit()
        self.claims.pop(client_id, None)
        self.rotations.pop(client_id, None)
        self.missed_rotation_alerted.pop(client_id, None)
        self.alert("gateway_retired", f"{reason}. Its key is removed and it "
                   "is no longer expected; `commission` brings it back.",
                   client_id)

    # -- key rotation by exchange (gateway/rotation.py) --

    def _key_row(self, client_id: str):
        return self.conn.execute(
            "SELECT hmac_key, next_key, key_state, provisional_until, "
            "rotation_id, rotation_started_at FROM gateways "
            "WHERE client_id = ?", (client_id,)).fetchone()

    def is_provisional(self, client_id: str) -> bool:
        row = self._key_row(client_id)
        return bool(row and row[0] and row[2] == "provisional")

    def keys_for(self, client_id: str):
        """Every key a frame from this gateway may be authenticated with
        right now: the derived key first if a rotation is waiting to be
        confirmed, then the current one. None if it has no usable key.

        A provisional key that was never used inside its time is no key:
        it has been on a screen for half an hour.
        """
        row = self._key_row(client_id)
        if not row or not row[0]:
            return None
        current, pending, state, until = row[0], row[1], row[2], row[3]
        if state == "provisional" and not pending:
            limit = machine.parse_time(until)
            if limit is not None and self.now_fn() > limit:
                return None
        keys = [bytes.fromhex(k) for k in (pending, current) if k]
        return tuple(keys)

    def send_key(self, client_id: str) -> bytes | None:
        """What the server signs with. The derived key as soon as it
        exists: seeing a frame under it is how the gateway learns the
        exchange worked and it may let go of the old one."""
        row = self._key_row(client_id)
        if not row or not row[0]:
            return None
        return bytes.fromhex(row[1] or row[0])

    def begin_rotation(self, client_id: str) -> dict | None:
        """The ROTATE_KEY payload, or None if there is nothing to send (no
        key, or an exchange already completed and waiting to be used).

        Asked twice, it gives the SAME payload: a gateway that answered
        the first and whose answer was lost must see the same rotation_id
        and repeat its answer, not derive a second key the server will
        never learn.

        The private half lives in this process only. A server restarted
        mid-exchange has lost it, and simply begins another.
        """
        row = self._key_row(client_id)
        if not row or not row[0] or row[1]:
            return None
        held = self.rotations.get(client_id)
        if held is None:
            private, public = rotation.keypair()
            held = self.rotations[client_id] = (secrets.token_bytes(
                rotation.ROTATION_ID_BYTES), private, public)
        rotation_id, _private, public = held
        signature = ed25519.sign(self.seed, rotation.signed_message(
            client_id, rotation_id, public))
        return {"rotation_id": rotation_id.hex(), "s_pub": public.hex(),
                "s_sig": signature.hex()}

    def complete_rotation(self, client_id: str, payload) -> tuple[bool, str]:
        """Take the gateway's public half and derive the new key. From here
        both keys are accepted from the gateway and the server signs with
        the new one. (ok, why not)."""
        row = self._key_row(client_id)
        if not row or not row[0]:
            return False, "this gateway has no key"
        try:
            rotation_id = bytes.fromhex(payload["rotation_id"])
            g_pub = bytes.fromhex(payload["g_pub"])
        except (KeyError, TypeError, ValueError, AttributeError):
            return False, "malformed ROTATE_ACK"
        if row[1] and row[4] == rotation_id.hex():
            return True, "already derived"         # a repeated answer
        held = self.rotations.get(client_id)
        if held is None or held[0] != rotation_id:
            return False, ("answers a rotation this server is not running "
                           "(restarted mid-exchange, or a stale answer)")
        _rid, private, public = held
        try:
            shared = rotation.shared_secret(private, g_pub)
            new_key = rotation.derive_key(bytes.fromhex(row[0]), shared,
                                          client_id, rotation_id, public, g_pub)
        except ValueError as e:
            return False, str(e)
        del self.rotations[client_id]
        self.conn.execute(
            "UPDATE gateways SET next_key = ?, rotation_id = ?, "
            "rotation_started_at = ? WHERE client_id = ?",
            (new_key.hex(), rotation_id.hex(), self.now_fn().isoformat(),
             client_id))
        self.conn.commit()
        return True, "derived"

    def key_used(self, client_id: str, key_index: int) -> bool:
        """Called for every authentic frame. When the gateway is first
        seen using the derived key, the old one is dropped: operator,
        2026-11-30, "the server should accept both until it sees the
        gateway use the new one, then drop the old." True if that
        happened now."""
        row = self._key_row(client_id)
        if not row or not row[1] or key_index != 0:
            return False
        was_provisional = row[2] == "provisional"
        self.conn.execute(
            "UPDATE gateways SET hmac_key = next_key, next_key = NULL, "
            "key_state = NULL, provisional_until = NULL, "
            "rotation_started_at = NULL WHERE client_id = ?", (client_id,))
        self.conn.commit()
        self.alert("key_rotated",
                   ("the typed commissioning key has been replaced and no "
                    "longer works" if was_provisional else
                    "the key has been replaced and the old one no longer "
                    "works") + ". The new key was never sent: both ends "
                   "derived it.", client_id)
        return True

    def abandon_stale_rotation(self, client_id: str) -> bool:
        """A derived key the gateway never used. Either its confirmation
        was lost and the gateway does not hold the key, or it is gone.
        Go back to the current key alone; the next heartbeat (provisional)
        or the next `rotate-key` starts a clean exchange."""
        row = self._key_row(client_id)
        if not row or not row[1]:
            return False
        started = machine.parse_time(row[5])
        if started is not None and (
                self.now_fn() - started).total_seconds() < ROTATION_TTL_S:
            return False
        self.conn.execute(
            "UPDATE gateways SET next_key = NULL, rotation_id = NULL, "
            "rotation_started_at = NULL WHERE client_id = ?", (client_id,))
        self.conn.commit()
        self.alert("rotation_abandoned",
                   f"the gateway did not use the new key within "
                   f"{ROTATION_TTL_S:.0f}s; still on the previous one", client_id)
        return True

    # -- pool issuance (§7, §11.2) --

    # -- which machine (gateway/machine.py) --

    def machine_of(self, client_id: str) -> dict | None:
        """What this gateway's last heartbeat said it is on: the open epoch
        plus `db_instance_id`. None until it has said."""
        row = self.conn.execute(
            "SELECT machine_json FROM gateways WHERE client_id = ?",
            (client_id,)).fetchone()
        try:
            data = json.loads(row[0]) if row and row[0] else None
        except ValueError:
            return None
        epoch = machine.clean_epoch(data)
        if epoch is not None:
            epoch["db_instance_id"] = data.get("db_instance_id")
        return epoch

    def stay(self, instance, epoch_id) -> dict | None:
        """The cabinet an epoch belongs to, named as it is named NOW."""
        if instance is None or epoch_id is None:
            return None
        return machine.stay_of(list(self.epochs_of(instance).values()), epoch_id)

    def note_machine(self, client_id: str, reported, instance=None) -> bool:
        """Record the epoch a heartbeat names, and say what kind of change
        it is when the epoch is a new one. True if the gateway was
        EXPELLED for turning up on a different cabinet.

        THE POLLER'S `reason` DECIDES, never a comparison of names. A RAM
        clear blanks the typed-in asset and serial, so "asset 246" followed
        by no name at all is the SAME cabinet -- the poller knows that from
        the meters and says `ram_clear`. Comparing names here would have
        announced a move and filed the cabinet's next accounting under a
        different machine.

        A MOVE TO A CABINET THAT IS NOT ON THIS FLOOR REMOVES THE KEY.
        Until 2026-11-30 any move was alerted and allowed, because
        carrying one gateway between cabinets is how the lab worked. The
        operator's rule, settled over that day:

          known gateway, known machine    -> the key stays (and if two
                                             gateways are then on one
                                             cabinet, note_claim takes
                                             both keys)
          known gateway, UNKNOWN machine  -> the key is removed. "This may
                                             be a stolen (but not yet
                                             noticed) gateway; attacker
                                             faking it as a gateway
                                             connected to a new egm."

        "Known" is the known_machines table, which only a person's act
        writes to; see open_db for why it is not read from the epochs.

        A MOVE IS DETECTED BY TWO TESTS, either one enough:
          * the poller says so -- a new epoch on the same database whose
            reason is not one of SAME_CABINET;
          * the SERVER sees it -- a non-blank serial that differs from
            the last non-blank serial this gateway reported under its
            present key. This one does not depend on the gateway's word
            for the reason, so a gateway that reports a new cabinet and
            calls it a RAM clear is judged all the same.
        A blank serial settles nothing and is never the evidence: a
        cleared cabinet reports one. Nor is it ever a known machine.

        `commission` forgets the binding, so the first cabinet a gateway
        reports under a new key is accepted, whatever it is.
        """
        now_on = machine.clean_epoch(reported)
        if now_on is None:
            return False
        before = self.machine_of(client_id)
        serial = (now_on.get("serial_number") or "").strip()
        serial = serial if serial.strip("0") else ""
        bound = (self.conn.execute(
            "SELECT bound_serial FROM gateways WHERE client_id = ?",
            (client_id,)).fetchone() or [None])[0]
        reason = now_on.get("reason")
        same_epoch = (before is not None and before.get("id") == now_on["id"]
                      and before.get("db_instance_id") == instance)
        new_database = (before is not None
                        and before.get("db_instance_id") != instance)
        was = machine.describe(before) if before else f"serial {bound}"
        moved = None
        if serial and bound and serial != bound:
            moved = f"serial {bound} -> {serial}"
        elif (before is not None and not same_epoch and not new_database
              and reason not in machine.SAME_CABINET):
            moved = (f"epoch {now_on['id']}, {reason}: {was} -> "
                     f"{machine.describe(now_on)}")

        # KNOWN GATEWAY, KNOWN MACHINE: the key stays. Operator, later on
        # 2026-11-30: "If the machine is a machine that was already on the
        # floor, it's safe to keep the key. It is only when a known gateway
        # connects to an unknown machine." A technician swapping two
        # gateways between two cabinets of this floor is the ordinary
        # case; a gateway reporting a cabinet nobody has ever put on this
        # floor is the stolen one. (Two gateways on ONE known cabinet is
        # still note_claim's business, and still costs both their keys.)
        if moved and serial and self.is_known_machine(serial):
            bound = None
            self.alert("machine_changed",
                       f"now on {machine.describe(now_on)}; was on {was}. "
                       "That cabinet is already on this floor, so the key is "
                       "KEPT. Its validation pool moved with it.", client_id)
        elif moved and self.take_move_authorisation(client_id):
            # A person at the server said this would happen, so a cabinet
            # nobody has seen is accepted this once, and is on the floor
            # from now on. Bound to the new cabinet (or to nothing yet, if
            # it reads blank).
            bound = None
            self.alert("machine_move_authorised",
                       f"now on {machine.describe(now_on)}; was on {was}. "
                       "That cabinet was NOT on this floor's list; the move "
                       "was authorised with `expect-move`, which is now used "
                       "up. Its validation pool moved with it.", client_id)
            self.know_machine(serial, "expect-move", client_id)
        elif moved:
            self.alert("machine_changed",
                       f"now on {machine.describe(now_on)}; was on {was}. "
                       "That cabinet is NOT on this floor's list. Its "
                       "validation pool moved with it. Commission the "
                       "gateway again, or authorise the move beforehand with "
                       "`expect-move`.", client_id)
            self.revoke_key(client_id, "connected to a cabinet that is not "
                            f"on this floor's list ({moved})")
            return True
        elif serial and not bound:
            # Its first report under this key: commissioning put it there.
            self.know_machine(serial, "commissioned", client_id)
        if serial and serial != bound:
            self.conn.execute("UPDATE gateways SET bound_serial = ? "
                              "WHERE client_id = ?", (serial, client_id))
        elif moved:
            self.conn.execute("UPDATE gateways SET bound_serial = NULL "
                              "WHERE client_id = ?", (client_id,))
        stored = dict(now_on, db_instance_id=instance)
        self.conn.execute("UPDATE gateways SET machine_json = ? WHERE client_id = ?",
                          (json.dumps(stored, sort_keys=True), client_id))
        self.conn.commit()
        if before is None:
            log(f"{client_id} is on {machine.describe(now_on)}")
        elif same_epoch or moved:
            pass             # a corrected name, or already said above
        elif new_database:
            self.alert("gateway_database_changed",
                       f"reports a different database instance. Its epochs "
                       f"count from the start again; now on "
                       f"{machine.describe(now_on)}.", client_id)
        else:
            log(f"{client_id}: new epoch {now_on['id']} ({reason}) on the same "
                f"cabinet, now reading {machine.describe(now_on)}")
        return False

    # -- the machines on this floor --

    def is_known_machine(self, serial: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM known_machines WHERE serial_number = ?",
            ((serial or "").strip(),)).fetchone() is not None

    def know_machine(self, serial, how: str, client_id: str | None = None) -> bool:
        """Put a cabinet on the floor's list. A blank or all-zero serial
        is not a cabinet and is never listed: a cleared cabinet reports
        one, and listing it would make every cleared cabinet "known".
        True if it was added now."""
        serial = (serial or "").strip()
        if not serial.strip("0"):
            return False
        added = self.conn.execute(
            "INSERT OR IGNORE INTO known_machines VALUES (?, ?, ?, ?)",
            (serial, utc_now(), how, client_id)).rowcount == 1
        self.conn.commit()
        return added

    def forget_machine(self, serial: str) -> bool:
        gone = self.conn.execute(
            "DELETE FROM known_machines WHERE serial_number = ?",
            ((serial or "").strip(),)).rowcount == 1
        self.conn.commit()
        return gone

    # -- a move a person authorised beforehand --

    def expect_move(self, client_id: str, minutes: float) -> str:
        """Authorise ONE move for this gateway, within `minutes` from now.
        Returns when it lapses. Overwrites an earlier authorisation."""
        until = (self.now_fn() + datetime.timedelta(minutes=minutes)).isoformat()
        self.conn.execute("UPDATE gateways SET move_allowed_until = ? "
                          "WHERE client_id = ?", (until, client_id))
        self.conn.commit()
        return until

    def cancel_move(self, client_id: str) -> None:
        self.conn.execute("UPDATE gateways SET move_allowed_until = NULL "
                          "WHERE client_id = ?", (client_id,))
        self.conn.commit()

    def move_allowed_until(self, client_id: str):
        """The lapse time of a live authorisation, or None."""
        row = self.conn.execute(
            "SELECT move_allowed_until FROM gateways WHERE client_id = ?",
            (client_id,)).fetchone()
        until = machine.parse_time(row[0]) if row else None
        return until if until is not None and until > self.now_fn() else None

    def take_move_authorisation(self, client_id: str) -> bool:
        """True, ONCE, if a person authorised a move that has not lapsed.

        Used up by the first move it covers. An authorisation that stayed
        open would turn "this gateway may move once, now" into "this
        gateway may be anywhere", which is the stolen-gateway case the key
        removal exists for. A lapsed one is cleared too, so `status` does
        not go on showing a permission that no longer holds.
        """
        allowed = self.move_allowed_until(client_id) is not None
        self.cancel_move(client_id)
        return allowed

    # -- two gateways, one cabinet --

    def live_claim(self, client_id: str) -> str | None:
        """The serial of the cabinet this gateway says it is polling RIGHT
        NOW, or None.

        "Right now" is the point. A gateway carried away from a cabinet
        goes on naming it until its poller reads another one, so the name
        alone is a stale claim, and two technicians swapping gateways
        would trip any rule built on it. What cannot be stale is the
        machine answering: `egm_status.online` is a meter row written in
        the last few cycles. No answer, no claim.

        A blank or all-zero serial is no claim either. A RAM-cleared
        cabinet reports one, and every cleared cabinet on a floor would
        otherwise be "the same machine".
        """
        row = self.conn.execute(
            "SELECT machine_json, last_heartbeat FROM gateways "
            "WHERE client_id = ?", (client_id,)).fetchone()
        if not row or not row[0] or not row[1]:
            return None
        try:
            on, beat = json.loads(row[0]), json.loads(row[1])
        except ValueError:
            return None
        serial = (on.get("serial_number") or "").strip()
        if not serial or not serial.strip("0"):
            return None
        if (beat.get("egm_status") or {}).get("online") is not True:
            return None
        return serial

    def note_claim(self, client_id: str, connected) -> list[str]:
        """Expel BOTH gateways when two connected ones poll the same cabinet.

        Operator, 2026-11-29: gateways may be swapped between machines and
        the system must bend to that -- "the only thing we definitely have
        to be careful is two gateways announcing (one fake) that are on
        the same egm. This may be an intruder."

        A cabinet has one host on its SAS line. Two gateways whose
        machines are both ANSWERING, both giving one serial, is therefore
        not a swap in progress: one of them is not connected to what it
        says it is. Both hold a valid key or they would not be here at
        all, so this is a cloned or stolen gateway, or a replayed
        identity -- or two cabinets that really do share a serial, which
        is worth knowing for its own sake.

        BOTH KEYS ARE REMOVED, AT ONCE. Operator, the same day: "two
        different gateways claiming they are on the same machine is
        immediate HMAC key removal. Both have to be kicked out the
        network." The server cannot tell which of the two is honest, and
        that is the argument FOR expelling both rather than against it:
        guessing leaves an intruder connected half the time. The alert
        names which claim is older, for whoever goes to look.

        WHAT THAT COSTS, so nobody is surprised by it: the gateway on the
        real cabinet loses its server until a person commissions it again.
        It goes on printing tickets from its pool; ticket-in, which the
        server authorises, is refused meanwhile. And one stolen key can
        therefore take one honest gateway down with it -- once, since the
        stolen key dies in the same act.

        Returns every gateway expelled (empty if none), so the caller can
        close their connections.
        """
        now = self.clock()
        self.beat_at[client_id] = now
        mine = self.live_claim(client_id)
        held = self.claims.get(client_id)
        if mine is None:
            self.claims.pop(client_id, None)
            self._forget_suspicions(client_id)
            return []
        if held is None or held[0] != mine:
            self.claims[client_id] = held = (mine, now, utc_now())
            self._forget_suspicions(client_id)
        proven = []
        for other in connected:
            pair = frozenset((client_id, other))
            if other == client_id or self.live_claim(other) != mine:
                self.suspected.pop(pair, None)
                continue
            theirs = self.claims.get(other)
            if theirs is None or theirs[0] != mine:
                self.claims[other] = theirs = (mine, now, utc_now())
            # PROOF, NOT A NAME. `online` stays true for two minutes after
            # a cable is pulled (EGM_ONLINE_WINDOW_S on the gateway), so a
            # technician who swaps two gateways briskly has, for a moment,
            # two gateways "online" on one serial. What an unplugged
            # gateway cannot do is get an ANSWER. So the conflict is only
            # suspected until BOTH have had a meter reading from that
            # cabinet since the moment it was first seen -- typically
            # within one heartbeat or two. An unplugged gateway never
            # does, its claim lapses, and nothing happens.
            started = self.suspected.setdefault(pair, now)
            if not all(self._answered_since(g, started, now)
                       for g in (client_id, other)):
                continue
            proven.append(other)
            first, second = ((other, client_id) if theirs[1] <= held[1]
                             else (client_id, other))
            since = {client_id: held[2], other: theirs[2]}
            self.alert(
                "machine_claimed_twice",
                f"{first} and {second} are both connected and both report a "
                f"machine that is ANSWERING with serial {mine}. One cabinet "
                f"has one host: one of these is not on the machine it names. "
                f"{first} has claimed it since {since[first]}, {second} since "
                f"{since[second]} (as far back as this server run saw). BOTH "
                "KEYS ARE REMOVED and both are disconnected. Find which "
                "gateway is physically on that cabinet and commission THAT "
                "one again; leave the other without a key.", second)
        if not proven:
            return []
        expelled = [client_id, *proven]
        for gateway in expelled:
            self._forget_suspicions(gateway)
            self.revoke_key(gateway, f"two gateways on one cabinet (serial "
                            f"{mine}): {' and '.join(expelled)}")
        return expelled

    def _forget_suspicions(self, client_id: str) -> None:
        for pair in [p for p in self.suspected if client_id in p]:
            del self.suspected[pair]

    def _answered_since(self, client_id: str, started: float, now: float) -> bool:
        """Has this gateway's machine answered it since `started`?

        From its last heartbeat's `meters_age_s`, aged by how long ago
        that heartbeat came. A gateway that does not report the figure
        has proved nothing.
        """
        row = self.conn.execute("SELECT last_heartbeat FROM gateways "
                                "WHERE client_id = ?", (client_id,)).fetchone()
        try:
            age = (json.loads(row[0]).get("egm_status") or {}).get("meters_age_s")
        except (TypeError, ValueError, AttributeError):
            return False
        if isinstance(age, bool) or not isinstance(age, (int, float)):
            return False
        read_at = self.beat_at.get(client_id, now) - age
        return read_at > started

    def _upsert_epochs(self, instance: str, client_id: str, epochs, now: str) -> dict:
        """Store the epochs a batch carries. Returns {epoch_id: epoch} for
        this gateway database, those just stored AND those stored before.
        Runs inside ingest's transaction."""
        for raw in epochs if isinstance(epochs, list) else []:
            epoch = machine.clean_epoch(raw)
            if epoch is None:
                continue
            self.conn.execute(
                "INSERT INTO machine_epochs (db_instance_id, epoch_id, client_id, "
                "started_at, ended_at, reason, serial_number, asset_number, "
                "sas_version, first_reported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                # The gateway is the authority on its own epochs, so what
                # it says now replaces what it said before: ended_at when
                # the epoch closes, and the serial or asset if it was read
                # late or corrected.
                "ON CONFLICT(db_instance_id, epoch_id) DO UPDATE SET "
                "ended_at = excluded.ended_at, reason = excluded.reason, "
                "serial_number = excluded.serial_number, "
                "asset_number = excluded.asset_number, "
                "sas_version = excluded.sas_version",
                (instance, epoch["id"], client_id, epoch["started_at"],
                 epoch["ended_at"], epoch["reason"], epoch["serial_number"],
                 epoch["asset_number"], epoch["sas_version"], now))
        return self.epochs_of(instance)

    def epochs_of(self, instance: str) -> dict:
        return {row[0]: dict(zip(machine.EPOCH_FIELDS, row))
                for row in self.conn.execute(
                    "SELECT epoch_id, started_at, ended_at, reason, "
                    "serial_number, asset_number, sas_version FROM machine_epochs "
                    "WHERE db_instance_id = ? ORDER BY epoch_id", (instance,))}

    def attribute(self, batch: int = 2000) -> dict:
        """Give a machine to rows that were ingested without one, where the
        epochs this server now holds can settle it.

        Rows drained before 2026-11-13 arrived with no epoch. The gateway
        will not send them again -- they are acknowledged -- but each
        carries its own timestamp, and the epochs for its database have
        since arrived. Placed by the same rule the gateway uses
        (machine.epoch_for), in batches, each its own transaction.

        Returns counts: placed, and left unknown with the reason. A row
        whose database has reported no epochs, or that predates the first
        one, STAYS unknown. That is not a failure to be retried into a
        guess.
        """
        placed = no_epochs = before_first = 0
        last = ("", "", 0)
        cache: dict = {}
        while True:
            rows = self.conn.execute(
                "SELECT db_instance_id, table_name, row_id, row_json FROM ingest "
                "WHERE epoch_id IS NULL AND (db_instance_id, table_name, row_id) "
                "> (?, ?, ?) ORDER BY db_instance_id, table_name, row_id LIMIT ?",
                last + (int(batch),)).fetchall()
            if not rows:
                break
            for instance, table, row_id, row_json in rows:
                last = (instance, table, row_id)
                if instance not in cache:
                    cache[instance] = self.epochs_of(instance)
                epochs = cache[instance]
                if not epochs:
                    no_epochs += 1
                    continue
                try:
                    row = json.loads(row_json)
                except ValueError:
                    row = {}
                epoch_id = machine.epoch_for(list(epochs.values()), row)
                epoch = epochs.get(epoch_id)
                if epoch is None:
                    before_first += 1
                    continue
                self.conn.execute(
                    "UPDATE ingest SET epoch_id = ? WHERE db_instance_id = ? "
                    "AND table_name = ? AND row_id = ? AND epoch_id IS NULL",
                    (epoch_id, instance, table, row_id))
                placed += 1
            self.conn.commit()
        return {"placed": placed, "no_epochs_reported": no_epochs,
                "before_first_epoch": before_first}

    def note_drain(self, client_id: str, queue_depth, money_depth=None) -> None:
        """Raise `drain_stalled` when a gateway has rows waiting and none
        are arriving. Called on every heartbeat.

        WHY THE SERVER, AND WHY NOW. The gateway used to say so itself:
        rows unacknowledged for 48 hours raised an alert from its
        maintenance job. That alert was removed on the operator's decision
        (2026-11-18, A48), and an undelivered row in a 30-day table is now
        reported on the gateway only after about a month. A gateway is
        also the wrong place to notice: it is headless, and the party that
        knows nothing is arriving is the one it is not arriving AT.

        It matters more than it did, too. The gateway now prunes on the
        strength of the acknowledgement, so a drain that has stopped is no
        longer just a disk filling -- it is the retention clock not
        starting, on rows that exist nowhere else.

        THE SIGNAL is this server's own count of rows committed from the
        gateway, against the gateway's own `queue_depth`. Not the
        gateway's `acked` marks: an older client does not send them, and
        "what I received" is a fact this side holds without being told.

        Three states it must not confuse, and does not:
          * nothing waiting           -> not stalled, however long
          * a backlog being worked    -> rows are arriving; not stalled
          * rows waiting, none coming -> stalled after DRAIN_STALL_S
        A gateway that is not connected sends no heartbeat and so never
        reaches here: silence is a different fault with a different sign
        (`last seen` in `status`).

        Once per episode. It says so again only after the drain has moved
        and stopped a second time.
        """
        if isinstance(queue_depth, bool) or not isinstance(queue_depth, int):
            return
        # Recorded before the stall logic, and recorded even when the
        # gateway is caught up: `recovery-status` needs the zero as much
        # as the backlog, and a gateway that never reports one is a
        # gateway nobody should reopen a floor on.
        if isinstance(money_depth, bool) or not isinstance(money_depth, int):
            money_depth = None
        self.conn.execute(
            "UPDATE gateways SET last_queue_depth = ?, last_money_depth = ?, "
            "last_depth_at = ? WHERE client_id = ?",
            (queue_depth, money_depth, utc_now(), client_id))
        self.conn.commit()
        now, received = self.clock(), self.rows_received.get(client_id, 0)
        last_count, waiting_since, alerted, last_beat = self.drain_progress.get(
            client_id, (received, None, False, now))
        # THE CLOCK COUNTS ONLY TIME THIS SERVER WATCHED ROWS WAIT. It
        # starts at the first heartbeat that shows rows waiting, and starts
        # again after a gap in heartbeats: a gateway that reconnects after
        # an hour offline with a backlog has not had a stalled drain for an
        # hour -- it has not had a link, and it gets its five minutes from
        # now. Measuring from "when the queue was last seen empty" called
        # that gateway stalled on its first heartbeat back.
        if now - last_beat > 4 * 15.0:
            waiting_since = None
        if queue_depth <= 0 or received != last_count:
            if alerted:
                log(f"{client_id}: drain is moving again "
                    f"({queue_depth} row(s) still waiting)")
            self.drain_progress[client_id] = (
                received, now if queue_depth > 0 else None, False, now)
            return
        if waiting_since is None:
            waiting_since = now
        self.drain_progress[client_id] = (last_count, waiting_since, alerted, now)
        if not alerted and now - waiting_since >= DRAIN_STALL_S:
            self.drain_progress[client_id] = (last_count, waiting_since, True, now)
            self.alert("drain_stalled",
                       f"reports {queue_depth} row(s) waiting to drain and "
                       f"this server has received none for "
                       f"{(now - waiting_since) / 60:.0f} minutes, with the "
                       "link up and heartbeats arriving. Until it drains, "
                       "those rows exist only on the gateway and its "
                       "retention clock has not started for them. Look for "
                       "event_too_large or database alerts from this gateway "
                       "above this one.", client_id)

    def note_sas_link(self, client_id: str, link) -> None:
        """Log each change of the gateway's serial-link state.

        `egm_status.online` is derived from the age of the last meter row
        and cannot tell a cable fault from a dead poller. `sas_link` is the
        poller's own word: up, reconnecting, or down (it gave up). A log
        line per CHANGE, not per heartbeat, and no alert here -- the
        gateway raises `sas_link_down` itself, once per outage, and two
        alerts for one fault is how a channel gets ignored.
        """
        state = link.get("state") if isinstance(link, dict) else None
        if client_id in self.sas_link_seen and self.sas_link_seen[client_id] == state:
            return
        first = client_id not in self.sas_link_seen
        self.sas_link_seen[client_id] = state
        if state is None:
            if not first:
                log(f"{client_id}: serial link state no longer reported")
            return
        log(f"{client_id}: serial link to the cabinet is {str(state).upper()}"
            + (f" ({link.get('detail')})" if link.get("detail") else ""))

    def _jump_send_sequences(self) -> None:
        """On start, move every gateway's send sequence up to the clock.

        §10.3: send-side counters "take a safety jump forward on restart,
        sized above anything that could have been sent in the unflushed
        window". For a restart that window is seconds. For a RESTORE FROM
        BACKUP it is however old the backup is -- and without a jump that
        covers it, a restored server's every frame carries a sequence
        number the gateway has already seen, the gateway rejects all of
        them as replays, and the link is up and useless. The server could
        not then ask for the rows it lost, which is the one thing a
        restore needs to do.

        Milliseconds since 1970 is above anything a previous run sent
        unless that run averaged more than a thousand frames a second
        since 1970, and it needs no state that a backup could be missing.
        Only ever raises a counter. The gateway's floor moves up with the
        first frame it accepts.
        """
        floor = int(time.time() * 1000)
        self.conn.execute("UPDATE gateways SET tx_seq = ? WHERE tx_seq < ?",
                          (floor, floor))
        self.conn.commit()

    def replay_needed(self, client_id: str, instance, acked) -> dict | None:
        """Has this server LOST rows the gateway was told it had?

        The gateway reports, per table, the highest row id this server ever
        acknowledged. If this server holds less, it has been restored from
        a backup older than those acknowledgements (or its database was
        emptied), and the missing rows exist only on the gateway -- kept
        there for exactly this, for the retention window and no longer.

        Returns the replay request to send, or None. No human decides and
        none is needed (the gateway is headless and so, here, is the
        server): the comparison is exact, and the remedy is idempotent --
        rows re-sent land on the same primary keys.
        """
        if not isinstance(instance, str) or not isinstance(acked, dict):
            return None
        held = dict(self.conn.execute(
            "SELECT table_name, MAX(row_id) FROM ingest WHERE db_instance_id = ? "
            "GROUP BY table_name", (instance,)))
        after = {}
        for table, gateway_max in acked.items():
            if (isinstance(gateway_max, bool) or not isinstance(gateway_max, int)
                    or not isinstance(table, str)):
                continue
            if held.get(table, 0) < gateway_max:
                after[table] = held.get(table, 0)
        key = (client_id, instance)
        if not after:
            self.replay_alerted.discard(key)
            return None
        if key not in self.replay_alerted:
            self.replay_alerted.add(key)
            missing = {t: f"hold up to {a}, gateway was acknowledged up to "
                          f"{acked[t]}" for t, a in after.items()}
            self.alert("rows_lost_on_server",
                       f"this server holds fewer rows than it acknowledged "
                       f"({missing}). Restored from a backup? Asking the "
                       "gateway to send them again.", client_id)
        return {"db_instance_id": instance, "after": after}

    def rows_by_machine(self, with_gateway: bool = False) -> list:
        """[(heading, [(table, count), ...])], one heading per cabinet.

        `with_gateway` adds which gateway the rows came through. Hardware,
        2026-11-30: three gateways had been on asset 246 in turn and
        `status` printed three identical headings, with nothing to say
        which block was the gateway commissioned five minutes earlier.

        Grouped by STAY, not by name: two unnamed cabinets are two
        headings, and one cabinet across a RAM clear is one. The name in
        the heading is read from the epochs now, so it follows a cabinet
        that was named after its rows arrived.
        """
        groups: dict = {}
        cache: dict = {}
        for instance, epoch_id, table, count in self.conn.execute(
                "SELECT db_instance_id, epoch_id, table_name, COUNT(*) FROM "
                "ingest GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"):
            if instance not in cache:
                cache[instance] = list(self.epochs_of(instance).values())
            stay = machine.stay_of(cache[instance], epoch_id)
            if stay is None:
                key = (1, "", 0)
                heading = ("machine unknown (ingested before the gateway "
                           "said; run `attribute`)")
            else:
                key = (0, instance, stay["first_epoch_id"])
                heading = machine.describe_stay(stay)
                if with_gateway:
                    via = sorted({c for (c,) in self.conn.execute(
                        "SELECT DISTINCT client_id FROM machine_epochs "
                        "WHERE db_instance_id = ? AND client_id IS NOT NULL",
                        (instance,))})
                    heading += ("  -- through gateway " + ", ".join(via)
                                if via else "  -- gateway not recorded")
                    heading += f" (database {str(instance)[:8]})"
            tables = groups.setdefault(key, (heading, {}))[1]
            tables[table] = tables.get(table, 0) + count
        return [(heading, sorted(tables.items()))
                for _key, (heading, tables) in sorted(groups.items())]

    def pool_size(self, client_id: str) -> int:
        """What a full issue gives this gateway."""
        row = self.conn.execute(
            "SELECT pool_size FROM gateways WHERE client_id = ?",
            (client_id,)).fetchone()
        return int(row[0]) if row and row[0] else self.pool_capacity

    def set_pool_size(self, client_id: str, size: int) -> None:
        if isinstance(size, bool) or not isinstance(size, int) \
                or not 1 <= size <= MAX_BATCH_NUMBERS:
            # Not a cap on the POOL -- rule 2 has none, and top-ups grow it.
            # A cap on ONE BATCH: the gateway refuses a batch larger than
            # this as malformed, so a full issue above it could never land.
            raise ValueError(
                f"a pool size is 1-{MAX_BATCH_NUMBERS}: a full issue travels "
                "as one batch and the gateway refuses a larger one")
        changed = self.conn.execute(
            "UPDATE gateways SET pool_size = ? WHERE client_id = ?",
            (size, client_id)).rowcount
        self.conn.commit()
        if not changed:
            raise ValueError(f"{client_id} is not commissioned")

    def rotation_size(self, client_id: str) -> int:
        """How many numbers a 35-hour rotation issues: rule 5's refill,
        max(15, used_24h), from this gateway's last heartbeat.

        UNTIL 2026-12-01 A ROTATION ISSUED THE FULL INITIAL POOL, and that
        was wrong. The spec change's worked examples say so in their
        second line: "Quiet machine at hour 35: about 5 used, 45
        unassigned and revoked, pool empty -> rule 5 refill -> max(15, 5)
        = 15 issued". The operator, pointing at that table: "average
        ticket consumption decides how many validation numbers are going
        to be placed on the validation pool."

        A rotation here retires the WHOLE unassigned pool (see
        rotation_sweep), so the pool is empty when it is refilled, which
        is exactly the case rule 4 sends to rule 5. A quiet machine got
        fifty numbers every thirty-five hours to print five tickets; a
        busy one got fifty when it had used three hundred, and went
        straight to low-water.

        The initial pool (`pool_size`) is for a gateway's FIRST pool only,
        which is rule 2.
        """
        row = self.conn.execute("SELECT last_heartbeat FROM gateways "
                                "WHERE client_id = ?", (client_id,)).fetchone()
        try:
            pool = (json.loads(row[0]).get("pool_status") or {}) if row and row[0] else {}
        except (ValueError, AttributeError):
            pool = {}
        return self.refill_size(client_id, pool if isinstance(pool, dict) else {})

    def refill_size(self, client_id: str, pool: dict) -> int:
        """Rule 5: max(15, used_24h), where used_24h is THE GATEWAY'S count.

        The server cannot count it. validation_pool is never drained, and
        ticket_out_history holds only tickets that printed -- so a server
        count misses a number that was assigned and then voided by a jam,
        which the pool has lost just the same (§11.2 never reuses it).

        Trusting a gateway's own figure means a faulty or compromised one
        can inflate its own pool. That is the spec change's stated,
        accepted decision ("no pool-size ceiling"); the only limit here is
        the size of one batch, and the low-water flag is still set on the
        next beat if one batch was not enough.
        """
        used = pool.get("used_24h")
        if isinstance(used, bool) or not isinstance(used, int) or used < 0:
            if client_id not in self.no_used_24h_noted:
                self.no_used_24h_noted.add(client_id)
                log(f"{client_id} does not report used_24h (an older gateway "
                    f"client). Refills are the minimum {MIN_REFILL} until it "
                    "is updated -- a busy machine will ask again and again.")
            used = 0
        return min(max(MIN_REFILL, used), MAX_BATCH_NUMBERS)

    @staticmethod
    def _parse(iso):
        if not iso:
            return None
        try:
            then = datetime.datetime.fromisoformat(iso)
        except ValueError:
            return None
        return then if then.tzinfo else then.replace(tzinfo=datetime.timezone.utc)

    def oldest_live_batch_age_hours(self, client_id: str):
        """How old the OLDEST numbers this gateway may still hold are, by
        this server's own clock -- never the gateway's (spec change, server
        notes). None when this server has issued it nothing.

        A replacement revokes every available number, so nothing older than
        the newest 'replace' batch can still be available; top-ups since
        then are younger. The newest replace's mint time is therefore the
        age of the oldest live number. Measured from created_at, the
        earliest of a batch's three timestamps, so the rotation is never
        late: the gateway's own 36 h alert counts from when it APPLIED the
        batch, which cannot be before it was minted.

        Parsed, not compared as text. This repository has already paid for
        comparing an isoformat() string against another as strings.
        """
        row = self.conn.execute(
            "SELECT created_at FROM pool_batches WHERE client_id = ? "
            "AND kind = 'replace' ORDER BY pool_epoch DESC LIMIT 1",
            (client_id,)).fetchone()
        then = self._parse(row[0]) if row else None
        if then is None:
            return None
        return (self.now_fn() - then).total_seconds() / 3600.0

    def rotation_due(self, client_id: str) -> bool:
        """Rule 6. True when this gateway's pool should be retired now.

        NOT while a batch is unacknowledged: until the gateway reports the
        newest epoch, both are potentially live (§7.4), and a rotation on
        top would make three. The unacknowledged batch is re-sent on the
        next heartbeat, and that re-send is the retry.
        """
        latest = self.latest_batch(client_id)
        if latest is None or latest[4] is None:
            return False
        age = self.oldest_live_batch_age_hours(client_id)
        return age is not None and age >= POOL_ROTATION_HOURS

    def rotation_missed(self, client_id: str):
        """The age in hours if this gateway is past the 36 h alert and has
        not been reported in the last hour; otherwise None. A gateway
        switched off for a week is a line an hour, not one every sweep."""
        age = self.oldest_live_batch_age_hours(client_id)
        if age is None or age < POOL_AGE_ALERT_HOURS:
            self.missed_rotation_alerted.pop(client_id, None)
            return None
        last = self.missed_rotation_alerted.get(client_id)
        if last is not None and self.clock() - last < 3600.0:
            return None
        self.missed_rotation_alerted[client_id] = self.clock()
        return age

    def latest_batch(self, client_id: str):
        return self.conn.execute(
            "SELECT pool_epoch, batch_uuid, kind, batch_json, acknowledged_at, "
            "sent_at FROM pool_batches WHERE client_id = ? "
            "ORDER BY pool_epoch DESC LIMIT 1", (client_id,)).fetchone()

    def mint_batch(self, client_id: str, count: int, kind: str,
                   floor_epoch: int = 0) -> dict:
        """Mint `count` numbers, sign them, record them. One transaction:
        a batch that exists on the wire and not in issued_numbers would be
        tickets this server cannot recognise as its own."""
        latest = self.latest_batch(client_id)
        epoch = max(latest[0] if latest else 0, floor_epoch) + 1
        batch_uuid = str(uuid.uuid4())
        # The SAME clock the rotation reads the age back with. Two clocks
        # here would be an age measured between two different instruments.
        now, numbers = self.now_fn().isoformat(), []
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            while len(numbers) < count:
                number = join_number(self.system_id, secrets.randbelow(10 ** 16))
                if self.conn.execute(
                        "SELECT 1 FROM tickets WHERE validation_number = ?",
                        (number,)).fetchone():
                    continue
                try:
                    self.conn.execute(
                        "INSERT INTO issued_numbers (validation_number, "
                        "client_id, pool_epoch, batch_uuid, issued_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (number, client_id, epoch, batch_uuid, now))
                except sqlite3.IntegrityError:
                    continue        # already issued, to anyone, ever: never again
                numbers.append(number)
            batch = sign_batch(self.seed, client_id, epoch, batch_uuid, numbers)
            self.conn.execute(
                "INSERT INTO pool_batches (client_id, pool_epoch, batch_uuid, "
                "kind, batch_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (client_id, epoch, batch_uuid, kind, json.dumps(batch), now))
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        log(f"minted {kind} for {client_id}: epoch {epoch}, {count} number(s), "
            f"batch {batch_uuid}")
        return batch

    def pool_decision(self, client_id: str, pool: dict):
        """What, if anything, to send this gateway about its pool, given
        what its heartbeat just reported. Returns (kind, batch) or None.

        Four cases, in order, and the order is the rule:
          1. it reports the newest batch          -> that batch is acknowledged
          2. it is behind an unacknowledged batch -> RE-SEND THE IDENTICAL one
          3. this server has never issued to it   -> REPLACE whatever it holds
          4. it is low                            -> top it up
        """
        try:
            epoch = int(pool.get("pool_epoch") or 0)
            available = int(pool.get("available_ids") or 0)
        except (TypeError, ValueError, AttributeError):
            return None
        reported_batch = pool.get("active_batch_uuid")
        latest = self.latest_batch(client_id)

        if latest is not None:
            l_epoch, l_uuid, l_kind, l_json, l_acked, _ = latest
            if epoch == l_epoch and reported_batch == l_uuid:
                if l_acked is None:
                    self.conn.execute(
                        "UPDATE pool_batches SET acknowledged_at = ? "
                        "WHERE batch_uuid = ?", (utc_now(), l_uuid))
                    self.conn.commit()
                    log(f"{client_id} acknowledged epoch {l_epoch} ({l_kind})")
            elif epoch < l_epoch and l_acked is None:
                # §7.2: "On mismatch the server re-sends the identical
                # batch; it never mints a new one merely because time
                # passed."
                return l_kind, json.loads(l_json)
            elif epoch < l_epoch:
                # It ACKNOWLEDGED this epoch once and now reports an older
                # one: its database was re-created or restored from a
                # snapshot. Re-sending the old batch would hand it numbers
                # it may already have printed -- duplicate tickets. §7.2
                # allows a fresh mint only once the original is known to be
                # gone, and a gateway that no longer holds it is that
                # knowledge. The old numbers stay in issued_numbers, so any
                # ticket already printed from them is still recognised.
                self.alert("pool_state_lost",
                           f"acknowledged epoch {l_epoch} earlier and now "
                           f"reports {epoch}. Its database was re-created or "
                           "restored. Issuing a replacement, not a resend.",
                           client_id)
                return "replace", self.mint_batch(
                    client_id, self.pool_size(client_id), "replace")
            elif epoch == l_epoch:
                self.alert("pool_epoch_conflict",
                           f"reports epoch {epoch} as batch {reported_batch}; "
                           f"this server issued it as {l_uuid}", client_id)
                return None
            else:
                # THE GATEWAY HOLDS A BATCH THIS SERVER HAS NO RECORD OF
                # ISSUING. Two ways to get here, and the remedy is the same:
                # this server was restored from a backup taken before that
                # batch was minted, or the gateway is running on a database
                # that was filled by something else.
                #
                # This used to alert and return None -- on every heartbeat,
                # four alerts a minute for ever -- and do nothing. Measured
                # 2026-11-17 against a restored server: the gateway went on
                # dispensing from the unknown batch, and every ticket it
                # printed was then refused at ticket-in as "not in tickets
                # table", because validity is this server's issued_numbers
                # and those numbers are not in it. The retention windows
                # exist so a restore loses nothing; this was the place a
                # restore lost money.
                #
                # So: the same rule as first contact. Numbers no ticket
                # table knows must not be printable, and the only way to
                # make them unprintable is to retire them. Minted ABOVE the
                # gateway's epoch, or it would be refused as stale.
                #
                # WHAT THIS DOES NOT REPAIR, said here so it is not assumed:
                # tickets ALREADY printed from the unknown batch. They reach
                # this server by the drain or the replay, raise
                # ticket_number_not_issued, and stay unredeemable until an
                # operator adds them. Recovering them needs the gateway to
                # keep each signed batch it accepts so it can present it
                # again and this server can check its own signature. That
                # is not built.
                self.alert("pool_issuance_lost",
                           f"reports pool epoch {epoch}; the newest this "
                           f"server has a record of issuing is {l_epoch}. "
                           "Restored from a backup, or the gateway is on a "
                           "database something else filled. Its available "
                           "numbers are unknown here and are being REPLACED. "
                           "Tickets already printed from them will be "
                           "refused until added by hand.", client_id)
                return "replace", self.mint_batch(
                    client_id, self.pool_size(client_id), "replace",
                    floor_epoch=epoch)
        if latest is None:
            # Nothing this server issued is on that gateway, so whatever it
            # holds as 'available' are numbers no ticket table knows --
            # seeded lab numbers, or another server's. A top-up would leave
            # them in the pool to be printed. Replace.
            if available:
                log(f"{client_id} holds {available} available number(s) this "
                    "server never issued; replacing its pool rather than "
                    "topping it up")
            return "replace", self.mint_batch(
                client_id, self.pool_size(client_id), "replace",
                floor_epoch=epoch)
        if pool.get("low_water"):
            # The flag IS the request (A25), answered on the beat that
            # carries it. No "and below capacity" test any more: there is
            # no capacity (rule 2), and the gateway computed its mark from
            # what it was actually filled to.
            return "topup", self.mint_batch(
                client_id, self.refill_size(client_id, pool), "topup")
        return None

    def mark_sent(self, batch_uuid: str) -> None:
        self.conn.execute("UPDATE pool_batches SET sent_at = ? WHERE batch_uuid = ?",
                          (utc_now(), batch_uuid))
        self.conn.commit()

    # -- ingest (§11.1) --

    def ingest(self, client_id: str, payload: dict) -> list[dict]:
        """Store a batch and return the ACK list. ONE transaction: the ACK
        is built from rows that are already committed, never before."""
        instance = payload.get("db_instance_id")
        events = payload.get("events")
        if not isinstance(instance, str) or not isinstance(events, list):
            raise ValueError("EVENT_BATCH needs db_instance_id and events")
        now, acks, notes = utc_now(), [], []
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            # Epochs first, in the same transaction: a row must never be
            # committed naming an epoch this server cannot resolve.
            epochs = self._upsert_epochs(instance, client_id,
                                         payload.get("epochs"), now)
            for event in events:
                table, row_id, row = event["table"], int(event["id"]), event["row"]
                if not isinstance(table, str) or not isinstance(row, dict):
                    raise ValueError("malformed event")
                epoch_id = event.get("epoch_id")
                epoch = epochs.get(epoch_id) if isinstance(epoch_id, int) else None
                # An epoch id this server has never been told about is
                # stored as unknown, not as an id pointing at nothing.
                self.conn.execute(
                    "INSERT INTO ingest (db_instance_id, table_name, row_id, "
                    "client_id, received_at, row_json, epoch_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(db_instance_id, table_name, row_id) DO UPDATE "
                    "SET epoch_id = excluded.epoch_id "
                    # A re-sent row changes nothing (§11.1) -- except to
                    # give a machine to one that had none.
                    "WHERE ingest.epoch_id IS NULL AND excluded.epoch_id IS NOT NULL",
                    (instance, table, row_id, client_id, now,
                     json.dumps(row, sort_keys=True),
                     epoch["id"] if epoch else None))
                where = (instance, epoch["id"]) if epoch else None
                if table == "ticket_out_history":
                    note = self._ticket_printed(client_id, row, now, where)
                    if note:
                        notes.append(note)
                elif table == "ticket_in_completions":
                    note = self._ticket_redeemed(client_id, row, now, where)
                    if note:
                        notes.append(note)
                acks.append({"db_instance_id": instance, "table": table,
                             "id": row_id})
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        for kind, detail in notes:
            self.alert(kind, detail, client_id)
        # Counted only here, after the commit: the stall check asks "has
        # anything ARRIVED", and a batch that was refused has not.
        self.rows_received[client_id] = (
            self.rows_received.get(client_id, 0) + len(acks))
        return acks

    def _ticket_redeemed(self, client_id: str, row: dict, now: str,
                         redeemed_in: tuple | None = None):
        """A drained ticket_in_completions row settles a ticket -- which
        machine took it, and when. Runs inside ingest's transaction.

        WHY INGEST AND NOT ONLY THE LIVE WIRE. Until 2026-11-28 this
        server learned a redemption in exactly one place,
        redemption_result(), reached only by a gateway talking to it in
        real time. ticket_in_completions drained into `ingest` and nothing
        ever read it. So after a restore the server could replay every row
        a gateway held and still not know that a ticket had been paid --
        which is how ...592187 (490) and ...294350 (1603), both redeemed
        an hour earlier, came back from the 2026-11-28 replay looking like
        live paper.

        Operator, same night: "Disaster recovery; server pulls all the
        data from gateways and learns which tickets were redeemed on which
        machines." That is this method. The attribution columns are the
        ones the live path already fills, so a redemption recovered from a
        replay is indistinguishable from one seen as it happened.

        A PENDING TICKET IS NOT TOUCHED. Pending means a gateway holds a
        live lease right now; a replayed completion arriving underneath
        that is a second claim on a ticket already settled once, so it is
        reported and the live path is left to resolve the lease.
        """
        try:
            number = self._bcd_digits(row.get("validation_data_hex") or "")
            status = int(row["machine_status"])
        except (KeyError, TypeError, ValueError):
            return None
        if number is None:
            return None
        # redemption_result()'s own rule, §12.2 step 3: "Redeemed is
        # written only on positive completion, never on authorisation."
        if status >> 5 != 0b000:
            return None
        existing = self.conn.execute(
            "SELECT state FROM tickets WHERE validation_number = ?",
            (number,)).fetchone()
        if existing is None:
            # Nothing to settle yet. reissue-printed reads these same rows
            # and will create it Redeemed rather than Open, so the gap
            # between the two is never a payable window.
            return None
        state = existing[0]
        if state == "Redeemed":
            return None                      # §11.1: a re-sent row changes nothing
        if state == "Pending":
            return ("redeemed_ticket_claimed_again",
                    f"...{number[-6:]} is Pending at {client_id}, but a "
                    "drained completion says a machine already redeemed it. "
                    "The lease is left alone; look at both machines.")
        if state == "Paid":
            return ("paid_ticket_also_redeemed",
                    f"...{number[-6:]} was paid at the cashdesk AND a "
                    "machine redeemed it. Balance NOT changed. This is a "
                    "double payment that has already happened.")
        instance, epoch = redeemed_in if redeemed_in else (None, None)
        # WHEN THE MACHINE TOOK IT, NOT WHEN WE HEARD ABOUT IT. The
        # completion row carries the gateway's own captured_at, within a
        # second or two of the redemption; `now` is whenever the replay
        # reached this server, which after a disaster recovery is TODAY
        # for every ticket however old.
        #
        # Operator, 2026-11-28: "after disaster recovery, i can't go
        # check the issue properly and i can't tell surveillance which
        # time frame they have to check on which machine." That is what
        # this column is for.
        self.conn.execute(
            "UPDATE tickets SET state = 'Redeemed', redeemed_by = ?, "
            "updated_at = ?, redeemed_at = ?, lease_client_id = NULL, "
            "redeemed_db_instance_id = ?, redeemed_epoch_id = ? "
            "WHERE validation_number = ? AND state != 'Redeemed'",
            (client_id, now, row.get("captured_at") or now,
             instance, epoch, number))
        return None

    def _ticket_printed(self, client_id: str, row: dict, now: str,
                        printed_in: tuple | None = None):
        """A drained ticket_out_history row becomes a ticket -- but only
        for a number THIS SERVER issued. Runs inside ingest's transaction."""
        try:
            number = join_number(int(row["validation_system_id"]),
                                 int(row["validation_number"]))
            amount = row.get("amount_cents")
            vtype = row.get("validation_type")
        except (KeyError, TypeError, ValueError):
            return None
        if amount is None or vtype is None:
            return None
        vtype = int(vtype)
        if vtype not in REDEEMABLE_TYPES and vtype not in CAGE_ONLY_TYPES:
            return None      # a redemption record or a no-receipt handpay
        issued = self.conn.execute(
            "SELECT client_id FROM issued_numbers WHERE validation_number = ?",
            (number,)).fetchone()
        existing = self.conn.execute(
            "SELECT state, amount_cents FROM tickets WHERE validation_number = ?",
            (number,)).fetchone()
        if existing is None and issued is None:
            # §7.1: a number the server did not issue is "at best, a ticket
            # the CMS has never heard of". It is recorded in `ingest` and
            # it is NOT made redeemable; an operator who knows what it is
            # can add it by hand.
            return ("ticket_number_not_issued",
                    f"a ticket for {amount} cents was printed with "
                    f"...{number[-6:]}, which this server never issued. Not "
                    "redeemable yet. After a restore, `reissue-printed` adds "
                    "these back with the amount THIS row carries; add-ticket "
                    "asks a human for the amount, which is how ...443468 came "
                    "to hold 919216 against a wire record of 216.")
        kind = REDEEMABLE_TYPES.get(vtype, "cashable")
        cage_only = 1 if vtype in CAGE_ONLY_TYPES else 0
        if existing is None:
            self.conn.execute(
                "INSERT INTO tickets (validation_number, state, amount_cents, "
                "kind, pool_id, cage_only, source, issuing_client_id, "
                "created_at, updated_at, note, issuing_db_instance_id, "
                "issuing_epoch_id) VALUES (?, 'Open', ?, ?, ?, ?, "
                "'egm', ?, ?, ?, ?, ?, ?)",
                (number, int(amount), kind, int(row.get("pool_id") or 0),
                 cage_only, client_id, now, now,
                 CAGE_ONLY_TYPES.get(vtype),
                 # The EPOCH it printed in, which names the machine and
                 # is not the gateway: a pool issued to one client_id
                 # prints wherever that gateway is plugged in.
                 printed_in[0] if printed_in else None,
                 printed_in[1] if printed_in else None))
            return None
        state, known = existing
        if state == "WfA":
            self.conn.execute(
                "UPDATE tickets SET state = 'Open', amount_cents = ?, kind = ?, "
                "cage_only = ?, updated_at = ?, note = 'amount arrived by drain' "
                "WHERE validation_number = ?",
                (int(amount), kind, cage_only, now, number))
            return None
        if known is not None and int(known) != int(amount):
            # §11.1, ingest protection: acknowledge, do not re-mutate, and
            # do not swallow the contradiction either.
            return ("late_event_contradicts_ticket",
                    f"...{number[-6:]} is {state} for {known} cents; a drained "
                    f"record says {amount}. Balance NOT changed.")
        return None

    # -- ticket-in (§12.2) --

    def _audit(self, number: str, action: str, *, actor: str, reason: str,
               at: str, changes: list | None = None) -> None:
        """Append to ticket_audit. DOES NOT COMMIT.

        Called inside the caller's transaction on purpose. An audit row
        written in a second transaction can be missing while the change it
        describes is present -- which is the one failure an audit trail
        must not have, because the gap looks exactly like a change nobody
        recorded.

        One row per FIELD, not per command. "Show me every re-valuation"
        is the question this table exists to answer, and a single row
        holding a packed diff turns that into string matching.
        """
        host = socket.gethostname()
        rows = changes or [(None, None, None)]
        self.conn.executemany(
            "INSERT INTO ticket_audit (at, validation_number, action, actor, "
            "reason, field, old_value, new_value, host) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(at, number, action, actor, reason,
              field, None if old is None else str(old),
              None if new is None else str(new), host)
             for field, old, new in rows])

    def add_ticket(self, number: str, amount_cents: int, kind: str = "cashable",
                   pool_id: int = 0, restricted_expiration: int = 0, *,
                   actor: str = "unknown",
                   reason: str = "add-ticket") -> None:
        """§12.7: a cashdesk-issued ticket, never in any pool."""
        if kind not in ALLOW_CODES:
            raise ValueError(f"kind must be one of {sorted(ALLOW_CODES)}")
        if amount_cents <= 0:
            raise ValueError("a ticket is worth more than nothing")
        # NOT split_number(): that refuses system ID 00, which is right for
        # a pool number (Table 15.8a) and wrong here. A ticket printed under
        # secure-enhanced validation carries a machine-generated number
        # whose first two digits are 00, and old test media usually does.
        number = normalise_number(number)
        now = utc_now()
        # EXPLICIT, because the implicit one is not enough. sqlite3 opens a
        # transaction on the INSERT and leaves it open; if the audit write
        # then raises and the caller carries on, the next commit anywhere
        # on this connection carries the ticket along WITHOUT its audit
        # row. That is precisely the state an audit trail must never
        # reach, and it would arrive silently.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT INTO tickets (validation_number, state, amount_cents, "
                "kind, pool_id, restricted_expiration, source, created_at, "
                "updated_at) VALUES (?, 'Open', ?, ?, ?, ?, 'cashdesk', ?, ?)",
                (number, amount_cents, kind, pool_id, restricted_expiration,
                 now, now))
            # A ticket appearing from nowhere is as interesting to an
            # auditor as one being re-valued, so both are recorded.
            self._audit(number, "add", actor=actor, reason=reason, at=now,
                        changes=[("amount_cents", None, amount_cents),
                                 ("kind", None, kind),
                                 ("pool_id", None, pool_id)])
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise


    @staticmethod
    def _bcd_digits(hex_text: str) -> str | None:
        """The 18-digit number inside a ticket-in row's validation data.

        Table 15.11b: nine BCD bytes, decoded big-endian, exactly as the
        poller does it (decode_bcd, then f"{n:018d}"). Inlined rather than
        imported from saspy so this module stays standalone.
        """
        try:
            data = bytes.fromhex(hex_text)
        except (TypeError, ValueError):
            return None
        if len(data) != 9:
            return None
        out = []
        for byte in data:
            high, low = byte >> 4, byte & 0x0F
            if high > 9 or low > 9:
                return None
            out.append(f"{high}{low}")
        return f"{int(''.join(out)):018d}"

    def _ticket_in_outcomes(self, client_id: str | None) -> tuple[set, set]:
        """(redeemed, presented), from REPLAYED ticket-in rows in `ingest`.

        ticket_out_history records that a ticket was PRINTED. It knows
        nothing about whether the customer later put it back in a machine.
        The server learns that from the live wire, in redemption_result(),
        and a replayed ticket_in_completions row lands in `ingest` without
        ever reaching that code -- so after a restore, a ticket that was
        printed, redeemed and PAID looks exactly like one still in
        somebody's pocket.

        Found 2026-11-28 during the DR wipe: ...592187 (490) and ...294350
        (1603), both redeemed an hour earlier, came back as never-issued.
        Re-adding those as Open would have made paid paper payable twice.
        """
        redeemed: dict[str, tuple] = {}
        presented: dict[str, list] = {}
        extra, params = "", ()
        if client_id is not None:
            extra, params = " AND client_id = ?", (client_id,)
        rows = self.conn.execute(
            "SELECT table_name, row_json, client_id, db_instance_id, epoch_id "
            "FROM ingest WHERE table_name IN "
            "('ticket_in_events', 'ticket_in_completions')" + extra,
            params).fetchall()
        for table, row_json, row_client, instance, epoch in rows:
            try:
                row = json.loads(row_json)
            except (TypeError, ValueError):
                continue
            number = self._bcd_digits(row.get("validation_data_hex") or "")
            if number is None:
                continue
            when = row.get("captured_at") or "?"
            if table == "ticket_in_events":
                # A REFUSAL IS PROOF THE TICKET WAS NOT PAID, and treating
                # it as "presented, outcome unknown" was circular: a
                # ticket missing from the authority is refused at the
                # machine, the refusal writes this row, and the row then
                # stopped reissue-printed from putting the ticket back --
                # so it could never become redeemable again. Hit on
                # 2026-11-28 with ...581858, a 619.90 restricted ticket
                # the operator had just tried to insert.
                #
                # Only SERVER ALLOW leaves the outcome genuinely open.
                decision = str(row.get("authority_decision") or "")
                if decision.startswith(("SERVER REJECT", "REFUSED LOCALLY")):
                    continue
                presented.setdefault(number, []).append(
                    (when, decision or "no decision recorded -- the poller "
                                       "had no server authority then"))

            if table != "ticket_in_completions":
                continue
            try:
                status = int(row["machine_status"])
            except (KeyError, TypeError, ValueError):
                presented.setdefault(number, []).append(
                    (when, "a completion with no readable status"))
                continue
            # redemption_result()'s own three-way rule, §12.2 step 3.
            # REJECTED IS NOT UNKNOWN: category >= 0b100 is the machine
            # saying it did not keep the ticket, which is proof of
            # non-payment exactly as a SERVER REJECT is. Only the middle
            # categories are genuinely unresolved.
            #
            # Missed on the first pass, and it mattered: six tickets the
            # operator was holding sat in "presented, outcome unknown"
            # when the machines had plainly handed them back.
            if status >> 5 >= 0b100:
                continue
            if status >> 5 == 0b000:
                # WHICH machine, not just that it happened. Operator,
                # 2026-11-28: "the server pulls all the data from gateways
                # and learns which tickets were redeemed on which
                # machines." A ticket recovered this way must be as well
                # attributed as one settled live.
                redeemed[number] = (row_client, instance, epoch, when)
                continue
            presented.setdefault(number, []).append(
                (when, f"a completion with status 0x{status:02X} -- neither "
                       "a positive redemption nor a rejection"))
        return redeemed, presented

    # How long a gateway keeps a redemption record. MUST equal
    # db_maintain.DEFAULT_RETENTION_HOURS, which is what actually prunes
    # them; a test asserts it, because the two live in different files
    # and nothing else would notice them drifting apart.
    #
    # WHY IT BOUNDS THIS COMMAND. "No redemption record" means a ticket
    # was never redeemed ONLY while a redemption would still be on the
    # gateway to find. Past that, silence means nothing -- the record may
    # simply have been pruned -- and restoring such a ticket to Open
    # would make paper the machine already ate payable again. Operator,
    # 2026-11-28: "if a ticket was already redeemed on the machine or at
    # the cashdesk, it must be refused."
    COMPLETION_RETENTION_HOURS = 30 * 24.0

    def reissue_printed(self, *, client_id: str | None = None,
                        actor: str = "unknown", reason: str = "",
                        apply: bool = False,
                        restore: str | None = None) -> dict:
        """Re-add tickets the EGM printed whose ISSUE record this server lost.

        After a restore, `tickets` and `issued_numbers` can be empty while
        the gateway still holds -- and replays -- every ticket_out_history
        row it ever drained. Those rows raise ticket_number_not_issued and
        the paper stays unredeemable until someone adds it by hand.

        Doing that by hand is how ...443468 came to carry 919216 cents
        against a wire record of 216 (seen 2026-11-28, printed 2026-11-12,
        re-typed 2026-11-13 "after the 2026-11-13 database loss"): a human
        entered an amount from memory and was wrong by a factor of 4,255.
        §11.1 refused to overwrite the drained row and raised
        late_event_contradicts_ticket instead, which is the only reason
        anybody found out.

        So this asks nobody to type an amount. Every field comes from the
        drained row the EGM itself produced, decoded exactly as
        _ticket_printed() would have decoded it had the issue record
        survived: kind and cage_only from the validation type, pool and
        expiration from the row, source 'egm' because an EGM printed it.

        DRY RUN unless `apply`. A number whose ingest rows DISAGREE on the
        amount is never added in either mode. The buffer can be re-read and
        a replay can re-send, so one ticket legitimately appears many
        times; two different amounts for one number is something an
        operator must look at, not something to resolve by picking one.
        """
        params: tuple = ()
        where = "WHERE table_name = 'ticket_out_history'"
        if client_id is not None:
            where += " AND client_id = ?"
            params = (client_id,)
        rows = self.conn.execute(
            f"SELECT client_id, row_json FROM ingest {where} ORDER BY row_id",
            params).fetchall()

        candidates: dict[str, dict] = {}
        conflicts: dict[str, set[int]] = {}
        not_a_ticket = 0
        for row_client, row_json in rows:
            try:
                row = json.loads(row_json)
                number = join_number(int(row["validation_system_id"]),
                                     int(row["validation_number"]))
                amount = int(row["amount_cents"])
                vtype = int(row["validation_type"])
            except (KeyError, TypeError, ValueError):
                continue
            if vtype not in REDEEMABLE_TYPES and vtype not in CAGE_ONLY_TYPES:
                not_a_ticket += 1      # a redemption record, or a no-receipt handpay
                continue
            if amount <= 0:
                continue
            seen = candidates.get(number)
            if seen is None:
                candidates[number] = {
                    "number": number,
                    "amount_cents": amount,
                    "validation_type": vtype,
                    "kind": REDEEMABLE_TYPES.get(vtype, "cashable"),
                    "cage_only": 1 if vtype in CAGE_ONLY_TYPES else 0,
                    "pool_id": int(row.get("pool_id") or 0),
                    "restricted_expiration": int(row.get("expiration") or 0),
                    "client_id": row_client,
                    "captured_at": row.get("captured_at"),
                    "ticket_date": row.get("ticket_date"),
                    "ticket_time": row.get("ticket_time"),
                }
            elif seen["amount_cents"] != amount:
                conflicts.setdefault(number, {seen["amount_cents"]}).add(amount)

        redeemed_numbers, presented_numbers = self._ticket_in_outcomes(client_id)
        restore = normalise_number(restore) if restore else None

        cutoff = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(hours=self.COMPLETION_RETENTION_HOURS))
        report: dict = {"applied": bool(apply), "to_add": [],
                        "to_add_redeemed": [], "presented_unresolved": [],
                        "older_than_retention": [],
                        "already_known": [], "conflicting": [],
                        "not_a_ticket": not_a_ticket}
        for number, cand in sorted(candidates.items()):
            if number in conflicts:
                report["conflicting"].append(
                    {"number": number, "amounts": sorted(conflicts[number])})
                continue
            in_tickets = self.conn.execute(
                "SELECT 1 FROM tickets WHERE validation_number = ?",
                (number,)).fetchone()
            in_issued = self.conn.execute(
                "SELECT 1 FROM issued_numbers WHERE validation_number = ?",
                (number,)).fetchone()
            if in_tickets is not None or in_issued is not None:
                report["already_known"].append(cand)
                continue
            if number in redeemed_numbers:
                # Printed AND paid. It belongs in the ledger so the money
                # is accounted for, but never as Open.
                cand["redeemed_at"] = redeemed_numbers[number]
                report["to_add_redeemed"].append(cand)
                continue
            if number in presented_numbers and number == restore:
                # The operator has the paper in hand, which is evidence
                # this server cannot see and the only thing that settles
                # it. Named one at a time, with a reason, and the amount
                # still comes off the wire -- never typed.
                cand["restored_by_hand"] = True
                report["to_add"].append(cand)
                continue
            if _printed_before(cand, cutoff):
                # Older than any redemption record the gateway still
                # keeps, so "no completion" proves nothing about it.
                report["older_than_retention"].append(cand)
                continue
            if number in presented_numbers:
                # Put into a machine, with no positive completion replayed.
                # Refused and handed back, or paid and the completion did
                # not survive -- the data cannot tell those apart, and the
                # difference is a double payment, so a person decides.
                cand["why_held"] = presented_numbers[number]
                report["presented_unresolved"].append(cand)
                continue
            report["to_add"].append(cand)

        if not apply:
            return report

        # One transaction per ticket, so a single failure cannot take the
        # rest of the batch with it, and never a ticket without its audit
        # row (the reason add_ticket is explicit about this too).
        added: dict[str, list] = {"to_add": [], "to_add_redeemed": []}
        for bucket, state in (("to_add", "Open"),
                              ("to_add_redeemed", "Redeemed")):
            for cand in report[bucket]:
                self._insert_reissued(cand, state, actor=actor, reason=reason)
                added[bucket].append(cand)
        report["to_add"] = added["to_add"]
        report["to_add_redeemed"] = added["to_add_redeemed"]
        return report

    def _insert_reissued(self, cand: dict, state: str, *, actor: str,
                         reason: str) -> None:
        """One ticket, one transaction, audit row inside it -- so a single
        failure cannot take the rest of a restore's batch with it, and a
        ticket can never land without the row that says where it came
        from (the reason add_ticket is explicit about this too)."""
        now = utc_now()
        note = ("restored from the gateway's drained ticket_out_history row "
                f"captured {cand['captured_at']}")
        if cand.get("restored_by_hand"):
            note += ("; it had been PRESENTED at a machine with no positive "
                     "completion, and was restored by name on the operator's "
                     "word that the ticket is in hand")
        if state == "Redeemed":
            note += ("; a positive ticket-in completion replayed for this "
                     "number, so it is PAID and must never be Open")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT INTO tickets (validation_number, state, amount_cents, "
                "kind, pool_id, restricted_expiration, cage_only, source, "
                "issuing_client_id, created_at, updated_at, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'egm', ?, ?, ?, ?)",
                (cand["number"], state, cand["amount_cents"], cand["kind"],
                 cand["pool_id"], cand["restricted_expiration"],
                 cand["cage_only"], cand["client_id"], now, now, note))
            if state == "Redeemed":
                by, instance, epoch, took_at = (
                    cand.get("redeemed_at") or (None, None, None, None))
                self.conn.execute(
                    "UPDATE tickets SET redeemed_by = ?, redeemed_at = ?, "
                    "redeemed_db_instance_id = ?, redeemed_epoch_id = ? "
                    "WHERE validation_number = ?",
                    (by, took_at, instance, epoch, cand["number"]))
            self._audit(
                cand["number"], "add", actor=actor, reason=reason, at=now,
                changes=[("amount_cents", None, cand["amount_cents"]),
                         ("kind", None, cand["kind"]),
                         ("pool_id", None, cand["pool_id"]),
                         ("cage_only", None, cand["cage_only"]),
                         ("state", None, state),
                         ("source", None,
                          "egm: drained wire record, not typed")]
                + ([("presented_override", None,
                     "restored despite an unresolved presentation")]
                   if cand.get("restored_by_hand") else []))
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def printed_amount(self, number: str) -> int | str | None:
        """What the EGM itself said this ticket was worth when it printed
        it, from the gateway's drained ticket_out_history rows.

        THIS IS NOT A COMPETING AUTHORITY. The ledger decides what gets
        paid -- operator, 2026-11-28: "value written isn't important,
        server ledger is definitive", which is the same rule validate()
        already follows when it answers with int(amount) and never the
        figure the ticket reports about itself.

        It is the one record of a ticket's worth that no human has
        touched: it came off LP 0x4D at the moment of printing. That makes
        it the only thing that can catch a LEDGER that is wrong, which is
        not hypothetical -- ...443468 held 919216 cents against this
        figure's 216, typed in after a database loss, and nobody knew for
        sixteen days.

        Returns the amount, None when the gateway has drained no printed
        record for this number, or the string 'conflict' when its rows
        disagree with each other -- which is its own alarm and never a
        reason to pick one.
        """
        seen: set[int] = set()
        for (row_json,) in self.conn.execute(
                "SELECT row_json FROM ingest WHERE table_name = "
                "'ticket_out_history'"):
            try:
                row = json.loads(row_json)
                if join_number(int(row["validation_system_id"]),
                               int(row["validation_number"])) != number:
                    continue
                seen.add(int(row["amount_cents"]))
            except (KeyError, TypeError, ValueError):
                continue
        if not seen:
            return None
        if len(seen) > 1:
            return "conflict"
        return seen.pop()

    # A cage can honour paper a machine will not: an Open ticket, and an
    # Expired one, which is the ordinary reason a customer comes to the
    # window at all.
    PAYABLE_STATES = ("Open", "Expired")
    # Unclear rather than settled. A supervisor can override with --force,
    # having looked; nothing overrides a state that already means "paid".
    FORCEABLE_STATES = ("Pending", "UNKNOWN_REDEMPTION")

    def pay_ticket(self, number: str, *, amount_cents: int | None = None,
                   actor: str = "unknown", reason: str = "",
                   force: bool = False) -> dict:
        """The cashdesk paid this ticket in cash. Record it, so no machine
        ever accepts it again.

        WHY THIS EXISTS. Until 2026-11-28 there was no transition to Paid
        at all -- the state was named in validate()'s refusal list and
        nothing ever wrote it. A ticket cashed at the window therefore
        stayed Open in this server for ever, and the machine would take it
        a second time. No disaster was required; that was simply the
        behaviour. Operator, 2026-11-28: "we have to make sure that
        already redeemed (or paid in cashdesk) tickets never get accepted
        by the machine. Only the open tickets will be accepted."

        validate() needed no change for this. It has exactly one path to
        `allow` and it requires state == 'Open', so every state this
        writes is already refused. The lock was built; this is the key the
        cashdesk turns.

        WHAT GETS PAID IS THE LEDGER'S FIGURE. Operator, 2026-11-28:
        "value written isn't important, server ledger is definitive." That
        is validate()'s rule too -- it answers with int(amount) and never
        with what the ticket claims about itself -- and pay-ticket has no
        business being the one place that works differently. `amount_cents`
        is therefore OPTIONAL: pass it and it is checked, leave it out and
        the ledger decides.

        THE CHECK THAT MATTERS IS NOT THE CASHIER'S EYES. It is the
        gateway's drained record of what the machine printed, which no
        human has touched. That is what caught ...443468 -- a ledger
        holding 919216 against a wire record of 216 -- and it runs on
        every payout, with nobody typing anything. A ledger the machine's
        own record contradicts pays NOTHING until a person has looked.

        A PENDING TICKET IS NOT PAID without --force: Pending means a
        gateway holds a live lease and is about to say how the redemption
        went. Paying underneath that is the double payment this command
        exists to prevent.
        """
        number = normalise_number(number)
        if amount_cents is not None and amount_cents <= 0:
            raise ValueError("a ticket is worth more than nothing")
        row = self.conn.execute(
            "SELECT state, amount_cents, cage_only, note FROM tickets "
            "WHERE validation_number = ?", (number,)).fetchone()
        if row is None:
            raise ValueError(
                f"{number} is not in the tickets table. The cage must not "
                "pay a number this server has never heard of; if the "
                "gateway printed it, `reissue-printed` adds it back with "
                "the amount off the wire.")
        state, ledger_amount, cage_only, note = row
        if state not in self.PAYABLE_STATES:
            if state == "WfA":
                raise ValueError(
                    f"{number} is WfA: this server is still waiting to learn "
                    "what it is worth. Pay nothing until the gateway has "
                    "drained the printed record.")
            if state not in self.FORCEABLE_STATES:
                raise ValueError(
                    f"{number} is {state}, not payable. This ticket has "
                    "already been settled -- paying it again is exactly "
                    "what this command exists to prevent.")
            if not force:
                why = ("a gateway holds a live lease on it right now and is "
                       "about to report the redemption"
                       if state == "Pending" else
                       "its machine redemption was never resolved")
                raise ValueError(
                    f"{number} is {state}: {why}. Pass --force to pay it "
                    "anyway, having checked the machine.")
        ledger_amount = int(ledger_amount or 0)
        if ledger_amount <= 0:
            raise ValueError(
                f"{number} has no amount in the ledger. Pay nothing until "
                "this server knows what it is worth.")
        if amount_cents is not None and ledger_amount != int(amount_cents):
            raise ValueError(
                f"you passed {amount_cents} cents and this server holds "
                f"{ledger_amount}. NOTHING has been paid. The ledger is what "
                "would be paid, so if that figure is wrong it has to be "
                "fixed, not worked around at the window.")

        # The one cross-check no human is part of. See printed_amount().
        printed = self.printed_amount(number)
        if printed == "conflict":
            self.alert("ticket_amount_mismatch",
                       f"...{number[-6:]}: the gateway's drained records "
                       "disagree with each other on what was printed; "
                       "cashdesk payout refused")
            raise ValueError(
                f"{number}: the gateway's own drained records disagree on "
                "what this ticket was printed for. NOTHING has been paid.")
        if printed is not None and printed != ledger_amount:
            self.alert("ticket_amount_mismatch",
                       f"...{number[-6:]}: ledger holds {ledger_amount}, the "
                       f"machine printed {printed}; cashdesk payout "
                       "refused")
            raise ValueError(
                f"{number}: this server holds {ledger_amount} cents but the "
                f"machine printed {printed}. NOTHING has been paid. The "
                "machine's record came off the wire and the ledger did not, "
                "so the ledger is the one to doubt -- see ...443468.")
        amount_cents = ledger_amount

        now = utc_now()
        entry = (f"[{now}] pay-ticket by {actor}: paid {amount_cents} cents "
                 f"at the cashdesk from {state} ({reason})")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            # The state guard is in the UPDATE as well as the read, so a
            # redemption landing between them cannot be overwritten.
            changed = self.conn.execute(
                "UPDATE tickets SET state = 'Paid', updated_at = ?, "
                "redeemed_by = ?, lease_client_id = NULL, "
                "note = COALESCE(note || char(10), '') || ? "
                "WHERE validation_number = ? AND state = ?",
                (now, f"cashdesk:{actor}", entry, number, state)).rowcount
            if not changed:
                self.conn.execute("ROLLBACK")
                raise ValueError(
                    f"{number} changed state while this was being paid. "
                    "NOTHING has been paid. Look at it again.")
            self._audit(number, "edit", actor=actor, reason=reason, at=now,
                        changes=[("state", state, "Paid"),
                                 ("paid_amount_cents", None, amount_cents)])
            self.conn.execute("COMMIT")
        except ValueError:
            raise
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return {"number": number, "was": state, "state": "Paid",
                "amount_cents": int(amount_cents),
                "cage_only": bool(cage_only)}

    def edit_ticket(self, number: str, *, amount_cents: int | None = None,
                    kind: str | None = None, pool_id: int | None = None,
                    reopen: bool = False, force: bool = False,
                    actor: str = "unknown", reason: str = "") -> dict:
        """Re-value or re-open a ticket already in the table. LAB USE.

        Operator, 2026-11-12: "i want to update value of a ticket that's
        printed on the machine to be able to reuse it on the machine."
        add-ticket refuses a number it already holds, which is right --
        §11.2 numbers are never reused -- and left no way to change the
        one field a lab needs to change: what the test media is worth.

        WHAT THIS IS. The stand-in's ticket table is the CMS's record of
        what a ticket is worth. Editing it does not alter the paper, the
        machine, or any meter; it changes what this server will ALLOW when
        that number is next presented. On a real floor that is a
        supervisor action with an audit trail behind it, which is why
        every change here is appended to the ticket's note with a
        timestamp, and why the old values are printed rather than
        silently replaced.

        A PENDING TICKET IS NOT TOUCHED without --force: Pending means a
        gateway holds a live lease on it right now (§12.2) and is waiting
        to tell us how the redemption went. Re-valuing underneath that
        would answer a question with one number and record another.
        """
        number = normalise_number(number)
        row = self.conn.execute(
            "SELECT state, amount_cents, kind, pool_id, note FROM tickets "
            "WHERE validation_number = ?", (number,)).fetchone()
        if row is None:
            raise ValueError(f"...{number[-6:]} is not in the tickets table; "
                             "add-ticket creates it")
        state, old_amount, old_kind, old_pool, note = row
        if state == "Pending" and not force:
            raise ValueError(
                f"...{number[-6:]} is Pending -- a gateway holds a live "
                "lease on it and is still to report the outcome. Wait for "
                "it, or pass --force if you know the lease is dead")
        if kind is not None and kind not in ALLOW_CODES:
            raise ValueError(f"kind must be one of {sorted(ALLOW_CODES)}")
        if amount_cents is not None and amount_cents <= 0:
            raise ValueError("a ticket is worth more than nothing")

        new_amount = old_amount if amount_cents is None else amount_cents
        new_kind = old_kind if kind is None else kind
        new_pool = old_pool if pool_id is None else pool_id
        new_state = "Open" if reopen else state

        if not reason.strip():
            raise ValueError(
                "--reason is required. An audit trail that records WHAT "
                "changed and not WHY answers the easy half of the question; "
                "the hard half is the one somebody asks months later")

        fields = []
        if new_amount != old_amount:
            fields.append(("amount_cents", old_amount, new_amount))
        if new_kind != old_kind:
            fields.append(("kind", old_kind, new_kind))
        if new_pool != old_pool:
            fields.append(("pool_id", old_pool, new_pool))
        if new_state != state:
            fields.append(("state", state, new_state))
        if not fields:
            return {"number": number, "state": state, "changes": []}
        changes = [f"{f} {o} -> {n}" for f, o, n in fields]

        now = utc_now()
        entry = f"[{now}] edit-ticket by {actor}: " + "; ".join(changes) \
                + f" ({reason})"
        # One transaction for the change and its audit row -- see
        # add_ticket for why the implicit one will not do.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._edit_within_transaction(
                number, new_amount, new_kind, new_pool, new_state,
                reopen, entry, now, actor, reason, fields)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        if new_state == "Open":
            # §12.2's lease lives in memory as well as in the row.
            self.leases.pop(number, None)
        return {"number": number, "state": new_state, "changes": changes}

    def _edit_within_transaction(self, number, new_amount, new_kind, new_pool,
                                 new_state, reopen, entry, now, actor,
                                 reason, fields) -> None:
        self.conn.execute(
            "UPDATE tickets SET amount_cents = ?, kind = ?, pool_id = ?, "
            "state = ?, updated_at = ?, "
            # REOPENING CLEARS THE LEASE AND THE REDEEMER. Leaving either
            # behind would make the next redemption look like a replay of
            # the last one to anybody reading this row afterwards.
            "lease_client_id = CASE WHEN ? THEN NULL ELSE lease_client_id END, "
            "lease_query_id = CASE WHEN ? THEN NULL ELSE lease_query_id END, "
            "redeemed_by = CASE WHEN ? THEN NULL ELSE redeemed_by END, "
            "note = COALESCE(note || char(10), '') || ? "
            "WHERE validation_number = ?",
            (new_amount, new_kind, new_pool, new_state, now,
             reopen, reopen, reopen, entry, number))
        # SAME TRANSACTION as the UPDATE above. An audit row that can be
        # missing while its change is present is not an audit trail.
        self._audit(number, "edit", actor=actor, reason=reason, at=now,
                    changes=fields)

    def validate(self, client_id: str, payload: dict):
        """§12.2. Returns (response_payload, pull_from) where pull_from is
        the client_id whose drain should be invited at once, or None."""
        query_id = payload.get("query_id")
        try:
            number = normalise_number(payload["validation_number"])
        except (KeyError, ValueError):
            return self._reject(client_id, query_id, None, REJECT_NEUTRAL,
                                "malformed validation number"), None
        reported = payload.get("reported_amount_cents") or 0
        pull_from = None

        # The compare-and-set. BEGIN IMMEDIATE takes the write lock before
        # the state is READ, so two gateways asking about one ticket are
        # serialised here and the second sees Pending.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT state, amount_cents, kind, pool_id, "
                "restricted_expiration, cage_only, issuing_client_id "
                "FROM tickets WHERE validation_number = ?", (number,)).fetchone()
            decision = None
            if row is None:
                issued = self.conn.execute(
                    "SELECT client_id, misses FROM issued_numbers "
                    "WHERE validation_number = ?", (number,)).fetchone()
                if issued is None:
                    code, reason = REJECT_NEUTRAL, "not in tickets table"
                else:
                    pull_from = issued[0]
                    self.conn.execute(
                        "UPDATE issued_numbers SET misses = misses + 1 "
                        "WHERE validation_number = ?", (number,))
                    if issued[1] >= 1:
                        # A second attempt still finds no detail: this is
                        # WfA now, not an ordinary drain lag (§12.2, §12.5).
                        now = utc_now()
                        self.conn.execute(
                            "INSERT INTO tickets (validation_number, state, "
                            "source, issuing_client_id, created_at, updated_at) "
                            "VALUES (?, 'WfA', 'egm', ?, ?, ?)",
                            (number, issued[0], now, now))
                        code, reason = REJECT_TRY_AGAIN, "WfA: amount not yet known"
                    else:
                        code, reason = (REJECT_TRY_AGAIN,
                                        "recognised, detail not yet drained")
            else:
                state, amount, kind, pool_id, expiration, cage_only, issuer = row
                if state == "Open" and cage_only:
                    code, reason = REJECT_NEUTRAL, "cage-only instrument"
                elif state == "Open" and reported and int(reported) != int(amount):
                    code, reason = (REJECT_AMOUNT_MISMATCH,
                                    f"ticket reports {reported} cents, ledger "
                                    f"holds {amount}")
                elif state == "Open":
                    self.conn.execute(
                        "UPDATE tickets SET state = 'Pending', lease_client_id = ?, "
                        "lease_query_id = ?, updated_at = ? "
                        "WHERE validation_number = ? AND state = 'Open'",
                        (client_id, query_id, utc_now(), number))
                    self.leases[number] = self.clock() + self.lease_s
                    decision = {"query_id": query_id, "decision": "allow",
                                "transfer_code": ALLOW_CODES[kind],
                                "amount_cents": int(amount),
                                "restricted_expiration": int(expiration or 0),
                                "pool_id": int(pool_id or 0), "reason": "Open"}
                elif state == "WfA":
                    pull_from = issuer
                    code, reason = REJECT_TRY_AGAIN, "WfA: amount not yet known"
                elif state == "Expired":
                    code, reason = REJECT_EXPIRED, "Expired"
                elif state == "Pending":
                    code, reason = REJECT_NEUTRAL, "Pending: lease held by another claim"
                else:
                    # Redeemed, Paid, VOID, AUTHORISED_FOR_PAYMENT,
                    # UNKNOWN_REDEMPTION: neutral on the glass, specific in
                    # the log.
                    code, reason = REJECT_NEUTRAL, state
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

        if decision is not None:
            self._log_validation(client_id, query_id, number, "allow",
                                 decision["transfer_code"], "Open",
                                 decision["amount_cents"])
            return decision, None
        if reason.startswith("ticket reports"):
            self.alert("ticket_amount_mismatch", f"...{number[-6:]}: {reason}",
                       client_id)
        if reason == "not in tickets table":
            self.alert("ticket_unrecognised",
                       f"...{number[-6:]} is in no tickets table and no "
                       "issued pool; escalate to investigation", client_id)
        return self._reject(client_id, query_id, number, code, reason), pull_from

    def _reject(self, client_id, query_id, number, code, reason) -> dict:
        self._log_validation(client_id, query_id, number, "reject", code, reason, 0)
        if number is not None:
            at = self.clock()
            recent = [t for t in self.rejects.get((client_id, number), [])
                      if at - t < REJECT_CYCLE_WINDOW_S] + [at]
            self.rejects[(client_id, number)] = recent
            if len(recent) == REJECT_CYCLE_THRESHOLD:
                # §12.2: a flag for the technician queue. "It pages nobody."
                self.alert("validator_inspection_flag",
                           f"{len(recent)} reject cycles on ...{number[-6:]} "
                           f"within {REJECT_CYCLE_WINDOW_S:.0f}s", client_id)
        return {"query_id": query_id, "decision": "reject",
                "transfer_code": code, "amount_cents": 0, "reason": reason}

    def _log_validation(self, client_id, query_id, number, decision, code,
                        reason, amount) -> None:
        on = self.machine_of(client_id) or {}
        self.conn.execute(
            "INSERT INTO validation_log (at, client_id, query_id, "
            "validation_number, decision, transfer_code, reason, amount_cents, "
            "db_instance_id, epoch_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (utc_now(), client_id, query_id, number, decision, code, reason,
             amount, on.get("db_instance_id"), on.get("id")))
        self.conn.commit()
        shown = f"...{number[-6:]}" if number else "(unreadable)"
        log(f"ticket-in {client_id} {shown}: {decision.upper()} "
            f"0x{code:02X} {reason}" + (f", {amount} cents" if amount else ""))

    def redemption_result(self, client_id: str, payload: dict) -> None:
        """§12.2 step 3: "Redeemed is written only on positive completion,
        never on authorisation.\""""
        try:
            number = normalise_number(payload["validation_number"])
            status = int(payload["machine_status"])
        except (KeyError, TypeError, ValueError):
            self.alert("redemption_result_invalid", json.dumps(payload)[:200],
                       client_id)
            return
        query_id = payload.get("query_id")
        self.conn.execute(
            "UPDATE validation_log SET result_status = ?, result_at = ? "
            "WHERE id = (SELECT id FROM validation_log WHERE client_id = ? "
            "AND query_id IS ? AND validation_number = ? ORDER BY id DESC LIMIT 1)",
            (status, utc_now(), client_id, query_id, number))
        row = self.conn.execute(
            "SELECT state, lease_client_id FROM tickets WHERE validation_number = ?",
            (number,)).fetchone()
        category = status >> 5
        positive, rejected = category == 0b000, category >= 0b100
        if row is not None and row[0] == "Pending" and row[1] == client_id:
            if positive:
                self.conn.execute(
                    "UPDATE tickets SET state = 'Redeemed', redeemed_by = ?, "
                    "updated_at = ?, redeemed_at = ?, lease_client_id = NULL, "
                    "redeemed_db_instance_id = ?, redeemed_epoch_id = ? "
                    "WHERE validation_number = ?",
                    (client_id, utc_now(), utc_now(),
                     (self.machine_of(client_id) or {}).get("db_instance_id"),
                     (self.machine_of(client_id) or {}).get("id"),
                     number))
                self.leases.pop(number, None)
                log(f"ticket ...{number[-6:]} REDEEMED at {client_id} "
                    f"(machine status 0x{status:02X})")
            elif rejected:
                # "The lease is released immediately on a rejected
                # completion status." Positive evidence that nothing moved.
                self.conn.execute(
                    "UPDATE tickets SET state = 'Open', updated_at = ?, "
                    "lease_client_id = NULL WHERE validation_number = ?",
                    (utc_now(), number))
                self.leases.pop(number, None)
                log(f"ticket ...{number[-6:]} back to Open: the machine "
                    f"reported 0x{status:02X} after authorisation")
            self.conn.commit()
        else:
            self.conn.commit()
            if positive:
                # A machine says it credited a ticket this server did not
                # have leased to it. That is money with no authorisation
                # behind it, and it must be loud.
                self.alert("redemption_without_lease",
                           f"machine status 0x{status:02X} (redeemed) for "
                           f"...{number[-6:]}, which is "
                           f"{row[0] if row else 'not in the tickets table'}",
                           client_id)

    def expire_leases(self) -> None:
        """§12.1: "A lease expiring never returns a ticket to Open: expiry
        proves no answer arrived in time, never that the answer was no.\""""
        at = self.clock()
        for number in [n for n, deadline in self.leases.items() if at >= deadline]:
            del self.leases[number]
            changed = self.conn.execute(
                "UPDATE tickets SET state = 'UNKNOWN_REDEMPTION', updated_at = ?, "
                "note = 'lease expired with no completion status' "
                "WHERE validation_number = ? AND state = 'Pending'",
                (utc_now(), number)).rowcount
            self.conn.commit()
            if changed:
                self.alert("lease_expired",
                           f"...{number[-6:]} had no REDEMPTION_RESULT in "
                           f"{self.lease_s:.0f}s; now UNKNOWN_REDEMPTION, locked")

    def expire_tickets(self, days: int = LIABILITY_WINDOW_DAYS) -> int:
        cutoff = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(days=days)).isoformat()
        changed = self.conn.execute(
            "UPDATE tickets SET state = 'Expired', updated_at = ? "
            "WHERE state = 'Open' AND created_at < ?", (utc_now(), cutoff)).rowcount
        self.conn.commit()
        return changed


class Connection:
    """One gateway's TCP connection."""

    def __init__(self, server: "Server", reader, writer):
        self.server, self.service = server, server.service
        self.reader, self.writer = reader, writer
        peer = writer.get_extra_info("peername")
        self.source = f"{peer[0]}:{peer[1]}" if peer else "?"
        self.client_id: str | None = None
        # invite_id -> when it was sent. More than one only when a pool
        # top-up had to go out while a drain invitation was still open.
        self.invites: dict[str, float] = {}

    async def send(self, message_type: int, payload: dict) -> None:
        # THE LAST GATE, under every other one. While the key a person
        # typed is still the current key, this gateway is sent the
        # rotation and nothing else, whoever is asking.
        if (message_type not in (MessageType.ROTATE_KEY,
                                 MessageType.ROTATE_CONFIRM)
                and self.service.is_provisional(self.client_id)):
            log(f"{self.client_id}: 0x{message_type:02X} not sent -- still on "
                "the typed commissioning key")
            return
        self.writer.write(self.service.encode(self.client_id, message_type, payload))
        await self.writer.drain()

    async def invite(self, pool=None, replay=None, maintain=None) -> None:
        """One outstanding invitation per gateway. The server sets the
        pace (§3): a second invite before the first is answered would be
        the server flooding itself."""
        if self.service.is_provisional(self.client_id):
            # Nothing is asked of a gateway on a typed key. And an
            # invitation recorded here but never answerable would block
            # the real one for half a minute once the key is replaced --
            # which is exactly what the end-to-end test caught.
            return
        now = time.monotonic()
        self.invites = {i: at for i, at in self.invites.items()
                        if now - at < INVITE_TIMEOUT_S}
        if (self.invites and pool is None and replay is None
                and maintain is None):
            return
        invite_id = f"inv_{secrets.token_hex(6)}"
        self.invites[invite_id] = now
        payload = {"invite_id": invite_id, "max_events": DRAIN_MAX_EVENTS}
        if pool is not None:
            payload["pool_topup"] = pool
            self.service.mark_sent(pool["batch_uuid"])
        if replay is not None:
            # Rides on the invitation: §10.2 has no message of its own for
            # it, and a replay is by nature followed by a drain.
            payload["replay"] = replay
        if maintain is not None:
            # The same carriage as a replay, for the same reason: §10.2
            # has no message for it. Two booleans; the gateway builds its
            # own command line and answers with an ALERT when the run ends.
            payload["maintain"] = maintain
        await self.send(MessageType.PULL_INVITE, payload)

    async def send_pool(self, kind: str, batch: dict) -> None:
        if kind == "replace":
            self.service.mark_sent(batch["batch_uuid"])
            await self.send(MessageType.POOL_REPLACE, batch)
        else:
            await self.invite(pool=batch)

    async def on_heartbeat(self, payload: dict) -> None:
        svc, cid = self.service, self.client_id
        pool = payload.get("pool_status") or {}
        svc.conn.execute(
            "UPDATE gateways SET last_heartbeat = ?, reported_epoch = ?, "
            "reported_batch = ? WHERE client_id = ?",
            (json.dumps(payload, sort_keys=True), pool.get("pool_epoch"),
             pool.get("active_batch_uuid"), cid))
        svc.conn.commit()
        if svc.note_machine(cid, payload.get("machine"),
                            payload.get("db_instance_id")):
            # Its key is gone. End the session that was opened with it
            # and send it nothing more, a pool least of all.
            self.writer.close()
            return
        svc.note_sas_link(cid, payload.get("sas_link"))
        expelled = svc.note_claim(cid, list(self.server.connections))
        if expelled:
            # The keys are already gone; this ends the sessions that were
            # authenticated with them. Nothing further is sent to either,
            # this heartbeat's pool decision included.
            for gateway in expelled:
                connection = self.server.connections.get(gateway)
                if connection is not None:
                    connection.writer.close()
            return
        svc.note_drain(cid, payload.get("queue_depth"),
                       payload.get("money_depth"))
        decision = svc.pool_decision(cid, pool)
        if decision is not None:
            await self.send_pool(*decision)
        replay = svc.replay_needed(cid, payload.get("db_instance_id"),
                                   payload.get("acked"))
        if replay is not None:
            await self.invite(replay=replay)
        elif payload.get("queue_depth") and (decision is None
                                             or decision[0] == "replace"):
            await self.invite()

    async def rotate(self) -> None:
        """Send whichever step of a key rotation is due."""
        svc, cid = self.service, self.client_id
        svc.abandon_stale_rotation(cid)
        offer = svc.begin_rotation(cid)
        if offer is not None:
            await self.send(MessageType.ROTATE_KEY, offer)
        else:
            # Derived and waiting. This frame is signed with the NEW key,
            # which is the whole of its message.
            await self.send(MessageType.ROTATE_CONFIRM, {})

    async def on_frame(self, got: frame.Frame) -> None:
        svc, cid, kind = self.service, self.client_id, got.message_type
        if kind == MessageType.ROTATE_ACK:
            ok, why = svc.complete_rotation(cid, got.payload)
            if ok:
                await self.send(MessageType.ROTATE_CONFIRM, {})
            else:
                svc.alert("rotation_failed", why, cid)
            return
        if svc.is_provisional(cid):
            # UNDER A TYPED KEY, ROTATION AND NOTHING ELSE. No pool, no
            # drain, no ticket answered: this key has been on a screen.
            # The gateway is given a pool by the first heartbeat it sends
            # under the key that replaces it, a moment from now.
            if kind == MessageType.HEARTBEAT:
                await self.rotate()
            else:
                svc.alert("refused_under_provisional_key",
                          f"message type 0x{kind:02X} ignored: the typed "
                          "commissioning key is only good for replacing "
                          "itself", cid)
            return
        if kind == MessageType.HEARTBEAT:
            await self.on_heartbeat(got.payload)
        elif kind == MessageType.EVENT_BATCH:
            if self.invites.pop(got.payload.get("invite_id"), None) is None:
                # §3 design rule 3: no backlog is ever pushed. A batch
                # nobody invited is not ingested.
                svc.alert("uninvited_batch",
                          f"EVENT_BATCH for invite "
                          f"{got.payload.get('invite_id')!r}, which is not "
                          "outstanding", cid)
                return
            try:
                acks = svc.ingest(cid, got.payload)
            except (KeyError, TypeError, ValueError) as e:
                svc.alert("event_batch_invalid", f"{type(e).__name__}: {e}", cid)
                return
            if acks:
                await self.send(MessageType.ACK, {"acks": acks})
                await self.invite()          # keep going until a batch is empty
        elif kind == MessageType.VALIDATION_QUERY:
            response, pull_from = svc.validate(cid, got.payload)
            await self.send(MessageType.VALIDATION_RESPONSE, response)
            target = self.server.connections.get(pull_from) if pull_from else None
            if target is not None:
                await target.invite()
        elif kind == MessageType.REDEMPTION_RESULT:
            svc.redemption_result(cid, got.payload)
        elif kind == MessageType.UPDATE_WANT:
            version, offset = got.payload.get("version"), got.payload.get("offset")
            piece = svc.release_piece(version, offset)
            if piece is None:
                svc.alert("update_piece_refused",
                          f"asked for {version!r} at {offset!r}, which this "
                          "server does not hold", cid)
            else:
                await self.send(MessageType.UPDATE_DATA, {
                    "version": version, "offset": offset,
                    "data": base64.b64encode(piece).decode("ascii")})
        elif kind == MessageType.ALERT:
            svc.alert(str(got.payload.get("kind")), str(got.payload.get("detail")),
                      cid, origin="gateway")
        # ON_DEMAND_RESULT: nothing here ever asks, so nothing is expected.

    async def run(self) -> None:
        svc, buffer, failures = self.service, bytearray(), 0
        try:
            while True:
                waiting_for = (AUTH_TIMEOUT_S if self.client_id is None
                               else FRAME_COMPLETION_TIMEOUT_S if buffer
                               else MISSED_HEARTBEATS * 15.0)
                try:
                    chunk = await asyncio.wait_for(self.reader.read(65536),
                                                   waiting_for)
                except asyncio.TimeoutError:
                    log(f"{self.client_id or self.source}: closing, nothing "
                        f"valid in {waiting_for:.0f}s")
                    return
                if not chunk:
                    return
                buffer += chunk
                while True:
                    try:
                        got = frame.decode(bytes(buffer), key_for=svc.keys_for,
                                           seq_floor=svc.rx_floor,
                                           expect_direction=frame.GATEWAY_TO_SERVER)
                    except frame.FrameTooShort:
                        break
                    except (frame.FrameLengthInvalid,
                            frame.FrameVersionUnsupported) as e:
                        log(f"{self.source}: unusable stream ({e}); closing")
                        return
                    except frame.ClientIdUnknown as e:
                        # A RETIRED gateway that is still powered knocks
                        # every few seconds for ever. That is expected,
                        # so it is one log line an hour and not an alert.
                        if svc.is_retired(str(e)):
                            svc.note_retired_knock(str(e), self.source)
                            return
                        # §10.6: counted per SOURCE, never per client_id.
                        svc.alert("unknown_client_id",
                                  f"from {self.source}: {e}")
                        return
                    except frame.SequenceRejected as e:
                        # §10.5: sequence reuse is the signature of a cloned
                        # key and "bypasses the ladder".
                        svc.alert("sequence_rejected",
                                  f"from {self.source}: {e}. A cloned key, or "
                                  "a gateway recommissioned on one side only.")
                        return
                    except frame.FrameError as e:
                        failures += 1
                        svc.alert("frame_rejected",
                                  f"from {self.source}: {type(e).__name__}: {e}. "
                                  "Check key provisioning before suspecting "
                                  "intrusion (§10.6).")
                        if failures >= 3:
                            return
                        del buffer[:4 + int.from_bytes(buffer[:4], "big")]
                        continue
                    del buffer[:got.size]
                    if self.client_id is None:
                        self.client_id = got.client_id
                        self.server.adopt(self)
                    elif got.client_id != self.client_id:
                        svc.alert("client_id_changed_mid_connection",
                                  f"{self.client_id} then {got.client_id} "
                                  f"from {self.source}")
                        return
                    svc.accept_seq(got.client_id, got.seq, self.source)
                    svc.key_used(got.client_id, got.key_index)
                    await self.on_frame(got)
        except (ConnectionError, OSError) as e:
            log(f"{self.client_id or self.source}: {type(e).__name__}: {e}")
        except Exception as e:      # noqa: BLE001 -- one gateway, not the service
            # A defect handling ONE gateway's frame must not take the
            # listener down with it. Loud, recorded, and that connection
            # closed; the gateway reconnects on its own.
            svc.alert("service_error", f"{type(e).__name__}: {e}", self.client_id)
        finally:
            self.server.drop(self)
            self.writer.close()


class Server:
    def __init__(self, service: Service):
        self.service = service
        self.connections: dict[str, Connection] = {}
        self.unauthenticated = 0
        # Far enough back that the first sweep runs as soon as the service
        # is up: a server restarted at hour 34.9 must not wait five minutes
        # more and deliver the rotation late.
        self.last_rotation_sweep = float("-inf")
        # Same reasoning as the rotation sweep: a server restarted after an
        # outage must not add fifteen minutes to a gateway that is already
        # overdue.
        self.last_maintenance_sweep = float("-inf")
        # 0 or None disables it. Set from `serve --auto-maintain-after`.
        self.auto_maintain_after_h: float = 0.0

    def adopt(self, connection: Connection) -> None:
        self.unauthenticated -= 1
        old = self.connections.get(connection.client_id)
        if old is not None and old is not connection:
            # One connection per gateway (§3). The newer one wins: a
            # gateway that rebooted reconnects before the server notices
            # the old socket is dead.
            old.writer.close()
        self.connections[connection.client_id] = connection
        log(f"{connection.client_id} connected from {connection.source}")

    def drop(self, connection: Connection) -> None:
        if connection.client_id is None:
            self.unauthenticated -= 1
        elif self.connections.get(connection.client_id) is connection:
            del self.connections[connection.client_id]
            log(f"{connection.client_id} disconnected")

    async def handle(self, reader, writer) -> None:
        if self.unauthenticated >= MAX_UNAUTHENTICATED:
            writer.close()
            return
        # The server already gives up after MISSED_HEARTBEATS, but only
        # because it is waiting to READ. Keepalive also catches a gateway
        # that vanished mid-write, and frees the slot without waiting out
        # that timeout.
        raw = writer.get_extra_info("socket")
        if raw is not None:
            frame.enable_keepalive(raw)
        self.unauthenticated += 1
        await Connection(self, reader, writer).run()

    async def rotation_sweep(self) -> None:
        """Rule 6, every ROTATION_SWEEP_S: retire any pool that has reached
        35 hours, and say so when one has passed 36 without it.

        A ROTATION HERE IS A FULL REPLACEMENT (POOL_REPLACE, §7.4) of the
        unassigned pool, refilled by consumption (rotation_size: rule 5,
        max(15, used_24h)), and that is a known step short of the spec
        change's rule 4, which revokes only the numbers that are actually
        stale and replaces half of them. That needs the number-level revoke
        and a signature that covers the revoke list, neither of which
        exists yet -- and a list-based revoke without the signature is the
        attack the spec change names. Until both exist, retiring the whole
        pool is the only revoke there is. It errs toward freshness: a
        top-up from an hour ago is retired with the rest.

        A gateway that is not connected cannot be rotated. It is not
        skipped silently: past 36 hours it is alerted, once an hour.
        """
        svc = self.service
        for (client_id,) in svc.conn.execute(
                "SELECT client_id FROM gateways WHERE retired_at IS NULL "
                "ORDER BY client_id").fetchall():
            connection = self.connections.get(client_id)
            if connection is not None and svc.rotation_due(client_id):
                age = svc.oldest_live_batch_age_hours(client_id)
                size = svc.rotation_size(client_id)
                log(f"rotating {client_id}: its oldest numbers are "
                    f"{age:.1f}h old (rotation at {POOL_ROTATION_HOURS:.0f}h); "
                    f"issuing {size}, which is max({MIN_REFILL}, what it used "
                    "in the last 24h)")
                batch = svc.mint_batch(client_id, size, "replace")
                try:
                    await connection.send_pool("replace", batch)
                except (ConnectionError, OSError):
                    pass     # unacknowledged, so the next heartbeat re-sends it
                continue
            age = svc.rotation_missed(client_id)
            if age is not None:
                why = ("not connected" if connection is None else
                       "connected, but its last batch is still unacknowledged")
                svc.alert("rotation_missed",
                          f"oldest numbers are {age:.1f}h old, past the "
                          f"{POOL_AGE_ALERT_HOURS:.0f}h alert; {why}. Tickets "
                          "it printed AND reported are redeemable as before; "
                          "one it printed and has not reported is unknown to "
                          "this server until its record arrives.", client_id)

    async def housekeeping(self) -> None:
        svc, last_expiry = self.service, 0.0
        while True:
            await asyncio.sleep(DRAIN_INVITE_INTERVAL_S)
            try:
                await self._housekeep_once(svc, last_expiry)
            except Exception as e:      # noqa: BLE001
                log(f"housekeeping error (continuing): {type(e).__name__}: {e}")
            if time.monotonic() - last_expiry > 3600:
                last_expiry = time.monotonic()

    def maintenance_sweep(self) -> str | None:
        """Queue a maintain for the most overdue connected gateway, if any.

        WHY THE SERVER NEEDS THIS AT ALL. A52 built the heartbeat field that
        lets the server SEE an unmaintained gateway, and argued that seeing
        was most of the benefit: *"the server can now see which gateways are
        unmaintained without having to be the thing that drives them."*
        That holds for a gateway whose timer is working. It does nothing for
        the three cases the field was built to expose -- timer absent, timer
        installed but stopped, and a timer that fires and defers every time
        -- where somebody has to notice the line and type a command.
        2026-11-26 is the example: six days, no timer, 80 MB -> 353 MB, on a
        gateway healthy in every other line of the report.

        WHY IT DOES NOT REPLACE THE TIMER. The gateway's timer works with no
        server at all, which is not hypothetical: on 2026-11-27 the
        operator's laptop was off for about 23 hours and the local timer
        pruned 273,114 rows without a server in sight. A server-driven-only
        design would have maintained nothing that day. So this is a safety
        net with a long fuse, not a scheduler: the default
        DEFAULT_AUTO_MAINTAIN_AFTER_H is 18 hours against a timer that fires
        every 12, so a working timer always gets there first and the server
        never queues anything.

        SELF-REGULATING, WITH NO MODE TO SET. "Overdue" is computed from the
        heartbeat's last completion whatever drove it -- the timer, a human,
        or this. Whoever runs first resets the clock and the other sees a
        recent run and skips. Nothing has to know which mechanism is in
        charge, which is why there is no flag for that.

        ONE GATEWAY PER SWEEP, deliberately. See MAINTENANCE_SWEEP_S.

        Returns the client_id queued, or None. Separate from the async
        housekeeping so it is testable without a running loop.
        """
        after_h = self.auto_maintain_after_h or 0.0
        if after_h <= 0:
            return None
        overdue: list[tuple[float, str]] = []
        for client_id in sorted(self.connections):
            row = self.service.conn.execute(
                "SELECT last_heartbeat FROM gateways WHERE client_id = ?",
                (client_id,)).fetchone()
            if not row or not row[0]:
                continue
            try:
                beat = json.loads(row[0])
            except (ValueError, TypeError):
                continue
            m = beat.get("maintenance")
            if not isinstance(m, dict):
                # A client older than A52 cannot be judged overdue; saying
                # so once is better than maintaining it on a guess.
                continue
            if m.get("last_done_at") is None:
                # Never completed one. Treat as maximally overdue rather
                # than as unknown: this is the 2026-11-26 case.
                since = float("inf")
            else:
                since = m.get("since_done_h")
                if not isinstance(since, (int, float)):
                    continue
                since = float(since)
            if since < after_h:
                continue
            overdue.append((since, client_id))
        if not overdue:
            return None
        overdue.sort(reverse=True)
        _, client_id = overdue[0]
        # DO NOT QUEUE A SECOND WHILE ONE IS IN FLIGHT. A maintain sits at
        # 'sent' for up to two minutes of running plus up to thirty of
        # waiting for zero credits, and the heartbeat's last-completed does
        # not move until it finishes -- so without this every sweep would
        # queue another one at a gateway that is already working.
        inflight = self.service.conn.execute(
            "SELECT 1 FROM commands WHERE client_id = ? AND kind = 'maintain' "
            "  AND state IN ('pending','sent') "
            "  AND created_at > strftime('%Y-%m-%dT%H:%M:%S', 'now', ?) "
            "LIMIT 1",
            (client_id, f"-{int(max(1.0, after_h) * 3600)} seconds")).fetchone()
        if inflight:
            return None
        self.service.conn.execute(
            "INSERT INTO commands (created_at, client_id, kind, detail) "
            "VALUES (?, ?, 'maintain', ?)",
            (utc_now(), client_id,
             json.dumps(AUTO_MAINTAIN_OPTIONS, sort_keys=True)))
        self.service.conn.commit()
        since, _ = overdue[0]
        self.service.alert(
            "maintenance_scheduled",
            f"queued automatically: this gateway last completed a run "
            + ("never" if since == float("inf") else f"{since:.1f}h ago")
            + f", past the {after_h:g}h --auto-maintain-after threshold. Its "
            f"own timer fires every 12h, so reaching this means the timer is "
            f"absent, stopped, or deferring. Same options as the timer: "
            f"prune acknowledged rows, only at zero credits, hold up to "
            f"30 min for zero, repeat while each run frees 5 MB.",
            client_id=client_id)
        return client_id

    async def _housekeep_once(self, svc, last_expiry: float) -> None:
        svc.expire_leases()
        for connection in list(self.connections.values()):
            try:
                await connection.invite()     # a no-op while one is outstanding
            except (ConnectionError, OSError):
                pass                          # its own reader will notice
        if time.monotonic() - last_expiry > 3600:
            svc.expire_tickets()
        if time.monotonic() - self.last_rotation_sweep >= ROTATION_SWEEP_S:
            self.last_rotation_sweep = time.monotonic()
            await self.rotation_sweep()
        if (time.monotonic() - self.last_maintenance_sweep
                >= MAINTENANCE_SWEEP_S):
            self.last_maintenance_sweep = time.monotonic()
            # Queues a commands row; the dispatch loop below sends it on
            # this same pass, so there is no extra round trip.
            self.maintenance_sweep()
        for cmd_id, client_id, kind in svc.conn.execute(
                "SELECT id, client_id, kind FROM commands "
                "WHERE state = 'pending' ORDER BY id").fetchall():
            connection = self.connections.get(client_id)
            if kind not in ("replace_pool", "aft_transfer", "maintain",
                            "rotate_key", "update", "restart"):
                state, detail = "failed", f"unknown command {kind!r}"
            elif connection is None:
                continue         # stays pending until that gateway connects
            elif svc.is_provisional(client_id):
                continue         # ...and until it is off the typed key
            elif kind == "restart":
                # "sent", and the outcome follows as an ALERT:
                # restart_done / _failed / _refused.
                options = json.loads(
                    svc.conn.execute("SELECT detail FROM commands WHERE id = ?",
                                     (cmd_id,)).fetchone()[0])
                await connection.send(MessageType.RESTART,
                                      {"services": options["services"]})
                state, detail = "sent", json.dumps(options, sort_keys=True)
            elif kind == "update":
                # "sent" means OFFERED. The gateway checks the signature,
                # fetches the pieces at its own pace, waits for the
                # machine to be idle if asked to, and reports by ALERT:
                # update_staged / _waiting / _done / _failed / _refused.
                options = json.loads(
                    svc.conn.execute("SELECT detail FROM commands WHERE id = ?",
                                     (cmd_id,)).fetchone()[0])
                manifest = svc.release_manifest(options.get("version"))
                if manifest is None:
                    state, detail = "failed", (
                        f"release {options.get('version')!r} is no longer "
                        "held by this server")
                else:
                    await connection.send(MessageType.UPDATE_OFFER, dict(
                        manifest, now=bool(options.get("now")),
                        wait_for_zero_s=int(options.get("wait_for_zero_s", 0))))
                    state, detail = "sent", json.dumps(options, sort_keys=True)
            elif kind == "rotate_key":
                if svc.begin_rotation(client_id) is None:
                    state, detail = "failed", "a rotation is already waiting"
                else:
                    await connection.rotate()
                    state, detail = "sent", ("ROTATE_KEY sent; a key_rotated "
                                             "alert follows when both ends "
                                             "are on the new key")
            elif kind == "maintain":
                # "sent", not "done": the run takes up to two minutes on
                # the gateway and its outcome comes back as an ALERT
                # (maintenance_done / _deferred / _failed / _refused).
                options = json.loads(
                    svc.conn.execute("SELECT detail FROM commands WHERE id = ?",
                                     (cmd_id,)).fetchone()[0])
                await connection.invite(maintain=options)
                state, detail = "sent", json.dumps(options, sort_keys=True)
            elif kind == "aft_transfer":
                # The payload was validated when it was queued; this just
                # delivers it. The gateway answers through the ordinary
                # event drain (lab_auto_actions), not with a reply frame:
                # an AFT takes seconds and may poll the machine a dozen
                # times to resolve a PENDING status, which is far longer
                # than a request/response on this link should hold open.
                payload = json.loads(
                    svc.conn.execute("SELECT detail FROM commands WHERE id = ?",
                                     (cmd_id,)).fetchone()[0])
                await connection.send(MessageType.AFT_TRANSFER, payload)
                state, detail = "sent", json.dumps(payload)
            else:
                latest = svc.latest_batch(client_id)
                if latest is not None and latest[4] is None:
                    # Until the gateway acknowledges, BOTH epochs are
                    # potentially live (§7.4). A third would make three.
                    continue
                batch = svc.mint_batch(client_id, svc.pool_size(client_id),
                                       "replace")
                await connection.send_pool("replace", batch)
                state, detail = "done", f"epoch {batch['pool_epoch']}"
            svc.conn.execute("UPDATE commands SET state = ?, detail = ? "
                             "WHERE id = ?", (state, detail, cmd_id))
            svc.conn.commit()


async def serve(args) -> None:
    conn = open_db(args.db)
    service = Service(conn, load_seed(args.db), system_id=args.system_id)
    server = Server(service)
    server.auto_maintain_after_h = float(
        getattr(args, "auto_maintain_after", 0) or 0)
    listener = await asyncio.start_server(server.handle, args.host, args.port)
    names = ", ".join(str(s.getsockname()) for s in listener.sockets)
    log(f"gateway service STAND-IN listening on {names}; database {args.db}")
    log(f"pool signing public key: {service.public_key.hex()}")
    known = [r[0] for r in conn.execute("SELECT client_id FROM gateways")]
    log(f"commissioned gateways: {', '.join(known) if known else 'NONE -- run commission first'}")
    # SAY WHICH MODE THIS IS, at startup, in both directions. A52's field
    # exists because a gateway nobody maintained looked healthy for six
    # days; a server nobody told to maintain anything should not look like
    # one that was.
    if server.auto_maintain_after_h > 0:
        log(f"automated maintenance ON: every "
            f"{MAINTENANCE_SWEEP_S / 60:.0f} min the most overdue connected "
            f"gateway is queued a maintain if it has not completed one for "
            f"{server.auto_maintain_after_h:g}h, ONE per sweep. The "
            f"gateway's own 12-hourly timer normally gets there first; "
            f"reaching this threshold means its timer is absent, stopped, "
            f"or deferring.")
    else:
        log("automated maintenance OFF (--auto-maintain-after not given). "
            "Each gateway's own timer is the only thing scheduling pruning; "
            "`status` shows which gateways have one and when each last "
            "completed a run.")
    async with listener:
        await asyncio.gather(listener.serve_forever(), server.housekeeping())


# --- command line ------------------------------------------------------------

def cmd_init(args) -> int:
    conn = open_db(args.db)
    path = signing_key_path(args.db)
    if path.exists():
        print(f"{path} already exists; keeping it. (Replacing the signing key "
              "invalidates the public key on every commissioned gateway.)")
    else:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(secrets.token_hex(ed25519.SEED_BYTES) + "\n")
        print(f"created pool signing key {path}")
    print(f"database {args.db} ready")
    print(f"pool signing PUBLIC key: {ed25519.public_key(load_seed(args.db)).hex()}")
    conn.close()
    return 0


def cmd_commission(args) -> int:
    conn = open_db(args.db)
    service = Service(conn, load_seed(args.db))
    existed = service.key_for(args.client_id) is not None
    key = service.commission(args.client_id, provisional=True)
    if args.pool_size is not None:
        try:
            service.set_pool_size(args.client_id, args.pool_size)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
    # A PLACEHOLDER MUST SURVIVE BEING PASTED INTO A SHELL -- and this one
    # did not. "<THIS-LAPTOP'S-IP>" is a redirection followed by an
    # unterminated quote: bash answers "THIS-LAPTOP: No such file or
    # directory" and then hangs waiting for the quote to close. The
    # comment below records that exact lesson being learned for the --db
    # placeholder on 2026-11-13, and this line was never given the same
    # treatment.
    host = args.server_host or "SERVER-IP-HERE"
    print(f"{'RE' if existed else ''}commissioned {args.client_id}. "
          "Sequence counters reset on this side.")
    if existed:
        print("The previous key for this client_id no longer works.")
    print()
    # THE SECRET IS NOT IN THE COMMAND ANY MORE, AND THE WARNING COMES
    # FIRST. Both changed on 2026-11-30 for the same reason.
    #
    # This printed a ready-to-paste line with a live HMAC key in it, and
    # the warning not to let that key escape was TWENTY LINES BELOW the
    # command -- after the reader had already copied it. On 2026-11-29 a
    # key reached a chat that way, for the second time. A warning placed
    # after the thing it warns about is decoration.
    #
    # The key is now typed at a prompt on the gateway, which is what
    # §10.5 asks for in the first place: "the technician enters the key
    # ON the device". getpass() does not echo it, so it is not on the
    # screen that gets photographed either.
    print("=" * 66)
    print("The HMAC key below is a SECRET and is shown once.")
    print(f"It is PROVISIONAL: good for {PROVISIONAL_KEY_TTL_S / 60:.0f} "
          "minutes, and only for replacing")
    print("itself. On the gateway's first connection the two ends agree a")
    print("new key that is never sent and never shown, and this one stops")
    print("working. (The gateway's client must be recent enough to know how;")
    print("an older one connects and is given nothing.)")
    print("TYPE it at the prompt on the gateway. Do not paste it into a")
    print("chat, a ticket, a repository, or a command line -- a key in a")
    print("command is kept in shell history and is readable by every user")
    print("on that box through `ps`.")
    print()
    print(f"    HMAC key:  {key}")
    print("=" * 66)
    print()
    print("Run this ON THE GATEWAY. It will ask for the key above;")
    print("nothing is echoed as you type.")
    print()
    print("The `cd` is part of the command, not advice. `python3 -m")
    print("gateway.client` only resolves from the repository directory --")
    print("run it anywhere else and python answers \"No module named")
    print("'gateway'\", which says nothing about directories.")
    print()
    print("REPLACE /PATH/TO/POLLER.sqlite3 with the SAME database your")
    print("poller writes to -- the path after --db in")
    print("/etc/systemd/system/nimasas-poller.service. The client and the")
    print("poller must share one file: the poller writes validation_queries")
    print("and the client is what carries them to this server.")
    print()
    # THE PLACEHOLDER MUST SURVIVE BEING PASTED INTO A SHELL.
    #
    # The first version of this read "--db <poller-db>", and the operator
    # pasted it verbatim on 2026-11-13: bash read < as a redirection and
    # answered "poller-db: No such file or directory". A placeholder that
    # breaks the line it is embedded in is worse than no placeholder.
    # /PATH/TO/POLLER.sqlite3 RATHER THAN POLLER_DB.sqlite3, and the
    # difference is the whole point of a placeholder.
    #
    # POLLER_DB.sqlite3 is a perfectly valid filename. Pasted literally it
    # does not fail -- sqlite3 CREATES it, empty, in whatever directory
    # the technician happened to be in. The client then runs happily
    # against a database the poller has never heard of, no validation
    # query ever reaches this server, and nothing says why. HANDOVER's
    # own working rules carry this: "sqlite3 silently creates an empty
    # database at a wrong path rather than erroring. It has cost us three
    # times."
    #
    # /PATH/TO/POLLER.sqlite3 is still shell-safe -- no redirection, no
    # quote, no glob -- but there is no /PATH directory, so sqlite3 says
    # "unable to open database file" and the technician reads the one
    # sentence that tells them what to substitute.
    # THE cd IS PRINTED AS PART OF THE COMMAND.
    #
    # "in the repository directory" was prose above a command that did not
    # do it, and on 2026-11-30 the operator ran the command from his home
    # directory and got:
    #
    #   /usr/bin/python3: Error while finding module specification for
    #   'gateway.client' (ModuleNotFoundError: No module named 'gateway')
    #
    # Which names neither the directory nor the fix. An instruction whose
    # precondition is prose is an instruction with a step missing: put the
    # step in the command.
    print("  cd /PATH/TO/NimaSAS        # where the gateway/ directory is")
    print(f"  python3 -m gateway.client commission --db /PATH/TO/POLLER.sqlite3 "
          f"--client-id {args.client_id} --server-host {host} "
          f"--server-port {args.port} "
          f"--server-public-key {service.public_key.hex()}"
          + (" --force" if existed else ""))
    print()
    # THIS LINE USED TO HARDCODE gateway.sqlite3 AND IT COST A LAB EVENING.
    #
    # 2026-11-13: the operator followed it exactly, so the client ran on
    # gateway.sqlite3 while the poller wrote soak.sqlite3. Separate files
    # mean the client never sees a single validation_queries row, so
    # --server-ticket-authority cannot work however correct everything
    # else is -- and the stale file carried its own pool epoch, which
    # surfaced later as "pool_epoch_ahead: reports epoch 4, ahead of the
    # newest this server issued (1)".
    #
    # The server cannot know the poller's path, so it must not pretend to.
    print("Then stop any client still running with the OLD key, and start")
    print("one on that same database:")
    print("  pkill -f 'gateway.client run'")
    print("  cd /PATH/TO/NimaSAS")
    print("  python3 -m gateway.client run --db /PATH/TO/POLLER.sqlite3")
    print()
    print("A client left running from before this recommission still holds")
    print("the old key, so the server will log 'AuthenticationFailed: bad")
    print("tag' once a second until it is stopped.")
    print()
    print("The key is printed ABOVE the command, not inside it, so that a "
          "copied command carries no secret. §10.5 has the technician type "
          "it on the device rather than send it over the floor network. If "
          "it has already been pasted somewhere it should not be, "
          "recommission this client_id: that mints a new key and the old "
          "one stops working immediately.")
    return 0


def cmd_pool_size(args) -> int:
    conn = open_db(args.db)
    service = Service(conn, load_seed(args.db))
    if service.key_for(args.client_id) is None:
        print(f"{args.client_id} is not commissioned.", file=sys.stderr)
        return 2
    if args.size is not None:
        try:
            service.set_pool_size(args.client_id, args.size)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
    size = service.pool_size(args.client_id)
    print(f"{args.client_id}: its INITIAL pool is {size} number(s).")
    print("That is its first pool, and what `replace-pool` issues. After "
          "that the pool follows what the machine uses: every 35-hour "
          f"rotation and every refill issues max({MIN_REFILL}, numbers used "
          "in the last 24h), so a quiet machine settles at 15-25 and a busy "
          "one at about 1.25 times its daily use.")
    if args.size is not None:
        if service.latest_batch(args.client_id) is None:
            print("Nothing has been issued to it yet, so its FIRST pool will "
                  "be this size.")
        else:
            print("It already holds a pool. To issue this size now:  python "
                  f"-m gateway.service replace-pool {args.client_id}")
    return 0


def _duration(seconds) -> str:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return "an unknown time"
    if seconds < 120:
        return f"{seconds:.0f}s"
    if seconds < 7200:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def describe_sas_link(link, egm=None) -> str:
    """One line for `status`: is the cabinet being polled, and if not, why.

    Two signals, read TOGETHER, because neither answers it alone:

      * `sas_link.state` is the poller's own word about the serial port:
        up, reconnecting, or down (it gave up).
      * `egm_status.online` is whether a meter row was written in the last
        two minutes -- whether polling is actually HAPPENING.

    The poller writes the link state only when it CHANGES, to spare the
    gateway's flash. So "up" may have been written days ago, and the age
    of that write says nothing: on a healthy gateway it is always old. A
    poller that has died leaves "up" behind it. What exposes that is the
    meters going stale while the link still reads up -- and that
    combination is a dead or hung POLLER, not a cable, which is a
    different visit by a different person.

    All of it is as of the gateway's last heartbeat, so `last seen` above
    must be recent for any of it to mean anything.
    """
    egm = egm if isinstance(egm, dict) else {}
    if not isinstance(link, dict) or not link.get("state"):
        return ("serial link: not reported (a gateway client older than "
                "2026-11-18, or a poller that has not started since)")
    state = str(link["state"])
    held = _duration(link.get("for_s"))
    detail = f" ({link['detail']})" if link.get("detail") else ""
    if state == "reconnecting":
        tries = (f", attempt {link['attempt']} of {link.get('max_attempts', '?')}"
                 if link.get("attempt") else "")
        return (f"serial link: RECONNECTING for {held}{tries} -- the poller "
                f"is alive and cannot open the port; check the cable{detail}")
    if state == "down":
        return (f"serial link: DOWN for {held} -- the poller gave up "
                f"reopening the port; nothing is polling this cabinet{detail}")
    if state == "up" and egm.get("online") is False:
        age = egm.get("meters_age_s")
        stale = (f"no meter row for {_duration(age)}" if age is not None
                 else "no meter row at all")
        # Until 2026-11-30 this said "the POLLER has stopped or hung; this
        # is not a cable fault". On the night of the 29th it said that of
        # a gateway whose poller was running and whose line had lost its
        # earth reference. The server sees one thing -- the port is open
        # and no meter has been read -- and that has two causes it cannot
        # tell apart, so it now names both and where to look.
        return (f"serial link: port reported OPEN, but {stale} -- either "
                "the poller has stopped or hung, or the line is not "
                "carrying long polls (cable, signal ground). On the "
                "gateway: `systemctl status nimasas-poller`, then the "
                "long-poll section of wire_diagnostics")
    return f"serial link: {state.upper()} for {held}"


def cmd_machines(args) -> int:
    conn = open_db(args.db)
    service = Service(conn, load_seed(args.db))
    print("CABINETS EACH GATEWAY HAS BEEN ON (oldest first)")
    instances = conn.execute(
        "SELECT DISTINCT client_id, db_instance_id FROM machine_epochs "
        "ORDER BY client_id, db_instance_id").fetchall()
    if not instances:
        print("  none reported yet. A gateway reports them with its next "
              "drain; one running a client from before 2026-11-13 never does.")
    for cid, instance in instances:
        epochs = service.epochs_of(instance)
        for stay in machine.stays(list(epochs.values())):
            marks = ",".join("?" * len(stay["epoch_ids"]))
            count = conn.execute(
                f"SELECT COUNT(*) FROM ingest WHERE db_instance_id = ? AND "
                f"epoch_id IN ({marks})", [instance] + stay["epoch_ids"]
            ).fetchone()[0]
            print(f"  {cid}: {machine.describe_stay(stay)}")
            print(f"      {stay['started_at']} -> {stay['ended_at'] or 'now'}; "
                  f"{count} row(s); epochs {stay['epoch_ids']}"
                  + (f"; RAM-cleared {stay['cleared']}x" if stay["cleared"] else ""))
    unknown = conn.execute(
        "SELECT COUNT(*) FROM ingest WHERE epoch_id IS NULL").fetchone()[0]
    if unknown:
        print(f"  {unknown} ingested row(s) have no machine yet; "
              "`attribute` places the ones the epochs above can settle.")
    return 0


def cmd_attribute(args) -> int:
    conn = open_db(args.db)
    result = Service(conn, load_seed(args.db)).attribute()
    print(f"placed {result['placed']} row(s) on a machine.")
    if result["no_epochs_reported"]:
        print(f"{result['no_epochs_reported']} left unknown: their gateway "
              "database has not reported any machine epochs yet (update the "
              "gateway client and let it drain once, then run this again).")
    if result["before_first_epoch"]:
        print(f"{result['before_first_epoch']} left unknown: recorded before "
              "the first epoch that gateway has, or carrying no timestamp.")
    return 0


def cmd_add_ticket(args) -> int:
    conn = open_db(args.db)
    service = Service(conn, load_seed(args.db))
    try:
        number = normalise_number(args.number)
        cents = round(float(args.amount) * 100)
        service.add_ticket(number, cents, args.kind, args.pool_id,
                           actor=args.actor or default_actor(),
                           reason=args.reason or "add-ticket")
    except sqlite3.IntegrityError:
        print(f"{args.number} is already in the tickets table.", file=sys.stderr)
        return 2
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    print(f"added ...{number[-6:]} as {args.kind}, {cents} cents, Open "
          "(source: cashdesk)")
    return 0


def egm_printed_at(ticket_date, ticket_time):
    """When the EGM says it PRINTED a ticket: MMDDYYYY + HHMMSS, as the
    machine reports them (Table 15.x), treated as UTC like
    meter_snapshot.py does. None when the machine gave nothing usable.

    NOT captured_at, which is when a gateway READ the record. The two
    differ by design: backfill_ticket_out_history() re-reads the
    machine's whole buffer at startup, so a ticket already recorded by
    one gateway database gets a fresh captured_at in the next one. The
    operator's own data showed it on 2026-11-28 -- one 619.90 ticket
    listed as "printed" at 2026-11-27T22:12 by 246-SOAK and again at
    2026-11-28T01:25 by 246. A ticket is not printed twice.

    ticket_out_history's own UNIQUE key is (validation_number,
    ticket_date, ticket_time), which is the schema saying the same thing.
    """
    date, time = str(ticket_date or ""), str(ticket_time or "")
    if len(date) != 8 or len(time) != 6 or not date.isdigit() or not time.isdigit():
        return None
    try:
        return datetime.datetime(int(date[4:8]), int(date[0:2]), int(date[2:4]),
                                 int(time[0:2]), int(time[2:4]), int(time[4:6]),
                                 tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def gateways_still_owing(conn, max_age_s: float | None = None):
    """[(client_id, why)] for every gateway that has not confirmed its
    money rows are all in. Empty means the floor's question is answered.

    The same reading `recovery-status` prints, shared so that
    reissue-printed cannot disagree with it.
    """
    if max_age_s is None:
        max_age_s = RECOVERY_SILENT_S
    now = datetime.datetime.now(datetime.timezone.utc)
    owing = []
    for client_id, _beat, money, _queue, at in conn.execute(
            "SELECT client_id, last_heartbeat, last_money_depth, "
            "last_queue_depth, last_depth_at FROM gateways ORDER BY client_id"):
        age = None
        if at:
            try:
                age = (now - datetime.datetime.fromisoformat(at)).total_seconds()
            except ValueError:
                age = None
        if money is None or age is None:
            owing.append((client_id, "has never reported a depth"))
        elif age > max_age_s:
            owing.append((client_id,
                          f"silent for {age / 60:.1f} min; its {money:,} "
                          "money row(s) cannot be confirmed"))
        elif money > 0:
            owing.append((client_id, f"{money:,} money row(s) still to come"))
    return owing


def _printed_before(cand: dict, cutoff) -> bool:
    """Was this ticket PRINTED before `cutoff`? UNKNOWN COUNTS AS OLD.

    Reads the EGM's own print time first. captured_at is only a fallback
    because it is when a GATEWAY read the record, and a backfill gives an
    old ticket a fresh one -- which would put a ticket well outside the
    retention window on the inside of it, the unsafe direction.

    A row with neither cannot be shown to be inside the window a
    redemption record survives, and the safe reading of "cannot be
    shown" is the one that does not make paper payable.
    """
    at = egm_printed_at(cand.get("ticket_date"), cand.get("ticket_time"))
    if at is None:
        captured_at = cand.get("captured_at")
        if not captured_at:
            return True
        try:
            at = datetime.datetime.fromisoformat(str(captured_at))
        except (TypeError, ValueError):
            return True
        if at.tzinfo is None:
            at = at.replace(tzinfo=datetime.timezone.utc)
    return at < cutoff


def cmd_reissue_printed(args) -> int:
    conn = open_db(args.db)
    service = Service(conn, load_seed(args.db))

    # THE FLOOR'S WAIT, ENFORCED HERE RATHER THAN REMEMBERED.
    #
    # A ticket printed at one gateway can be redeemed at another, so a
    # print record only means "never redeemed" once EVERY gateway has
    # delivered its redemption rows. Run this while one is still
    # draining and that gateway's redemptions are invisible: its tickets
    # are restored as Open and the machine pays them twice.
    #
    # This is exactly what the operator's floor rule buys -- 7.5 minutes
    # per hundred machines, "re-pull up to 30 days data from the
    # gateway" -- so the tool refuses rather than relying on the clock
    # having been honoured.
    owing = gateways_still_owing(conn)
    if owing and args.apply and not args.force:
        print("NOT APPLIED. These gateways have not confirmed their money "
              "rows are all in, and a redemption they still hold would be "
              "invisible here:", file=sys.stderr)
        for client_id, why in owing:
            print(f"  {client_id}: {why}", file=sys.stderr)
        print("\n  Wait for `recovery-status` to come back clear. "
              "--force overrides, and means accepting that a ticket "
              "redeemed at a gateway still draining may be restored as "
              "payable.", file=sys.stderr)
        return 2
    if owing:
        print(f"NOTE: {len(owing)} gateway(s) have not confirmed their money "
              "rows are in, so this list may be wrong. `recovery-status` "
              "says which.\n")
    report = service.reissue_printed(
        client_id=args.client_id,
        actor=args.actor or default_actor(),
        reason=args.reason,
        apply=args.apply,
        restore=args.restore)

    def money(cents: int) -> str:
        return f"{cents / 100:,.2f}"

    for c in report["conflicting"]:
        print(f"CONFLICT {c['number']}: the drained rows disagree on the "
              f"amount ({', '.join(money(a) for a in c['amounts'])}). NOT "
              "added, in either mode -- this one needs a human.",
              file=sys.stderr)

    rows = report["to_add"]
    if not rows and not report["to_add_redeemed"]:
        print("nothing to restore: every printed ticket this server has "
              "ingested is already known to it, already paid, or needs a "
              "human.")
    else:
        total = sum(r["amount_cents"] for r in rows)
        print(f"{'RESTORED' if report['applied'] else 'WOULD restore'} "
              f"{len(rows)} ticket(s) to Open, {money(total)} in total:")
        for r in rows:
            if r["cage_only"]:
                what = CAGE_ONLY_TYPES.get(r["validation_type"], "cage-only")
                print(f"  {r['number']}  {money(r['amount_cents']):>13}  "
                      f"{what} -- CAGE ONLY, never redeemable at a machine")
            else:
                print(f"  {r['number']}  {money(r['amount_cents']):>13}  "
                      f"{r['kind']:<13} pool {r['pool_id']}")
    paid = report["to_add_redeemed"]
    if paid:
        total = sum(r["amount_cents"] for r in paid)
        print()
        print(f"{'RESTORED' if report['applied'] else 'WOULD restore'} "
              f"{len(paid)} ticket(s) as REDEEMED, {money(total)} in total -- "
              "a redemption was replayed for each, so these were already "
              "PAID and are recorded as such, never as payable:")
        for r in paid:
            print(f"  {r['number']}  {money(r['amount_cents']):>13}  PAID")

    unresolved = report["presented_unresolved"]
    if unresolved:
        total = sum(r["amount_cents"] for r in unresolved)
        print()
        print(f"NOT ADDED -- {len(unresolved)} ticket(s), {money(total)} in "
              "total, were put into a machine with no positive completion "
              "replayed. Refused and handed back, or paid with the "
              "completion lost: the data cannot tell those apart and the "
              "difference is a double payment. Decide each one:")
        for r in unresolved:
            print(f"  {r['number']}  {money(r['amount_cents']):>13}")
            for when, why in r.get("why_held", []):
                print(f"      {when}: {why}")
        print("  If you are HOLDING one of these, the machine did not keep "
              "it, and that is evidence this server cannot see. Restore it "
              "by name:")
        print("    reissue-printed --restore <18 digits> --reason \"...\" "
              "--apply")
        print("  The amount still comes off the wire record. Nothing is "
              "typed, and the override is audited.")

    old = report["older_than_retention"]
    if old:
        total = sum(r["amount_cents"] for r in old)
        print()
        print(f"NOT RESTORED -- {len(old)} ticket(s), {money(total)} in "
              "total, were printed longer ago than a gateway keeps its "
              "redemption records. For those, the absence of a redemption "
              "proves nothing: it may simply have been pruned. Restoring "
              "them could make paper the machine already ate payable "
              "again, so they need a person and the stored tickets.")
        for r in old[:20]:
            print(f"  {r['number']}  {money(r['amount_cents']):>13}  "
                  f"printed {r['captured_at']}")
        if len(old) > 20:
            print(f"  ... and {len(old) - 20} more")

    if report["already_known"]:
        print(f"({len(report['already_known'])} already in the tickets table, "
              "or still issued -- left alone.)")
    if report["not_a_ticket"]:
        print(f"({report['not_a_ticket']} drained row(s) were redemption "
              "records or no-receipt handpays, not tickets.)")
    if (rows or paid) and not report["applied"]:
        print()
        print("THIS WAS A DRY RUN -- nothing was written. Check the amounts "
              "against the paper you are holding, then re-run with --apply.")
        print("Restoring puts back the server's own record of a ticket the "
              "EGM printed. It never invents one, and never makes an "
              "already-redeemed ticket payable.")
    return 0


def cmd_pay_ticket(args) -> int:
    conn = open_db(args.db)
    service = Service(conn, load_seed(args.db))
    try:
        cents = None if args.amount is None else round(float(args.amount) * 100)
        result = service.pay_ticket(
            args.number, amount_cents=cents,
            actor=args.actor or default_actor(), reason=args.reason,
            force=args.force)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    print(f"{result['number']}: {result['was']} -> Paid, "
          f"{result['amount_cents'] / 100:,.2f} paid at the cashdesk. "
          "No machine will accept this number again.")
    if result["cage_only"]:
        print("(a cage-only instrument -- the window was the only place it "
              "could ever have been paid.)")
    return 0


# A heartbeat is every 15 s (§15). Four missed is the same patience
# MISSED_HEARTBEATS uses before calling a gateway gone, halved: this
# question is "may a floor open", not "is something wrong".
RECOVERY_SILENT_S = 60.0
# The operator's floor rule, 2026-11-28: employees keep the floor out of
# play for this long per hundred machines, rounded up to the hundred.
# "So if it is 150 machines, they'll prevent customers playing for 15
# minutes." It is a BACKSTOP for gateways that never report, not the
# gate -- the gate is every gateway reporting zero money rows waiting.
FLOOR_MINUTES_PER_100 = 7.5


REFUSAL_TRACE_SQL = """
WITH rej AS (
  SELECT at, validation_number AS n, transfer_code, reason, client_id
    FROM validation_log
   WHERE decision <> 'allow' AND at > ?
), printed AS (
  SELECT printf('%02d%016d',
                json_extract(row_json, '$.validation_system_id'),
                json_extract(row_json, '$.validation_number')) AS n,
         json_extract(row_json, '$.amount_cents')    AS cents,
         json_extract(row_json, '$.validation_type') AS vtype,
         json_extract(row_json, '$.ticket_date')     AS tdate,
         json_extract(row_json, '$.ticket_time')     AS ttime,
         json_extract(row_json, '$.captured_at')     AS seen_at,
         db_instance_id, client_id AS printed_by
    FROM ingest WHERE table_name = 'ticket_out_history'
)
SELECT rej.at, rej.n, rej.reason, rej.client_id,
       (SELECT state FROM tickets WHERE validation_number = rej.n),
       (SELECT 1 FROM issued_numbers WHERE validation_number = rej.n),
       (SELECT updated_at FROM tickets WHERE validation_number = rej.n),
       (SELECT redeemed_by FROM tickets WHERE validation_number = rej.n),
       p.cents, p.vtype, p.tdate, p.ttime, p.seen_at,
       p.db_instance_id, p.printed_by
  FROM rej LEFT JOIN printed p ON p.n = rej.n
 ORDER BY rej.at
"""


def cmd_refusals(args) -> int:
    """Every ticket this server refused lately, and where its number came
    from -- or that it came from nowhere this server has ever seen.

    The second answer is the useful one. A refused number with no print
    record anywhere means no gateway reporting to THIS database has ever
    told it that ticket existed, which usually means the ticket was
    printed while a different gateway database was the live one and that
    database has not drained here.
    """
    conn = open_db(args.db)
    since = (datetime.datetime.now(datetime.timezone.utc)
             - datetime.timedelta(minutes=args.minutes)).isoformat()
    rows = conn.execute(REFUSAL_TRACE_SQL, (since,)).fetchall()
    if not rows:
        print(f"no ticket was refused in the last {args.minutes:g} minutes.")
        return 0

    # ONE LINE PER REFUSAL, one block per ticket. The same ticket is
    # often recorded by more than one gateway database -- a backfill
    # re-reads the machine's buffer -- and listing each copy as a
    # separate "printed" made one ticket look like two.
    seen: dict = {}
    for row in rows:
        seen.setdefault(row[1], []).append(row)
    # the print-record columns moved along by two
    C = 8

    # COUNT REFUSALS, NOT JOIN ROWS. One refusal of a ticket two gateway
    # databases both recorded comes back twice from the LEFT JOIN, and
    # reporting that as two refusals would overstate every ticket the
    # operator has tried on more than one poller.
    refusals = len({(r[0], r[1]) for r in rows})
    print(f"{refusals} refusal(s) on {len(seen)} ticket(s) in the last "
          f"{args.minutes:g} minutes\n")
    unknown = []
    for n, group in seen.items():
        at, _n, reason, asked_by, state, issued, settled_at, settled_by = \
            group[0][:8]
        stamps = sorted({r[0] for r in group})
        times = [s[11:19] for s in stamps]
        print(f"  {n}  at {asked_by}")
        print(f"      refused {len(stamps)}x ({', '.join(times)}): {reason}")
        if state:
            # THE STATE IS NOW, THE REASON WAS THEN. A ticket refused for
            # being absent and since restored and played reads "refused:
            # not in tickets table" beside "holds it as Redeemed", and
            # both are true of different moments.
            detail = _redemption_line(conn, n) or f"now {state}"
            print(f"      this server holds it: {detail}")
        elif issued:
            print("      issued by this server, detail not drained yet")
        records = {(r[C], r[C+1], r[C+2], r[C+3])
                   for r in group if r[C] is not None}
        if not records:
            print("      NO PRINT RECORD on this server -- no gateway "
                  "reporting here has ever said this ticket exists")
            unknown.append(n)
        for cents, vtype, tdate, ttime in sorted(records):
            kind = REDEEMABLE_TYPES.get(int(vtype), f"type 0x{int(vtype):02X}")
            when = egm_printed_at(tdate, ttime)
            stamp = (when.isoformat(sep=" ", timespec="seconds") if when
                     else f"machine said date={tdate!r} time={ttime!r}")
            by = sorted({f"{r[C+5]} on {r[C+4]}" for r in group
                         if r[C] == cents})
            print(f"      EGM printed it {stamp} as {kind}, "
                  f"{int(cents) / 100:,.2f}")
            print(f"      recorded by: {'; '.join(by)}")
    if unknown:
        print(f"\n{len(unknown)} of them have no print record here. If those "
              "tickets are real paper, the gateway database that printed "
              "them has not drained to this server -- a poller that was "
              "replaced, or one whose client is not running. Its "
              "ticket_out_history still holds the proof; nothing else "
              "does.")
    return 0


def cmd_aft_limit(args) -> int:
    """Show or set a machine's AFT ceiling for one day."""
    conn = open_db(args.db)
    rows = conn.execute("SELECT client_id FROM gateways ORDER BY client_id"
                        ).fetchall()
    if args.client_id:
        if not conn.execute("SELECT 1 FROM gateways WHERE client_id = ?",
                            (args.client_id,)).fetchone():
            print(f"{args.client_id} is not commissioned.", file=sys.stderr)
            return 2
        rows = [(args.client_id,)]

    if args.set is not None:
        if not args.client_id:
            print("--set needs a client_id: the ceiling is per machine.",
                  file=sys.stderr)
            return 2
        cents = None if args.set.lower() == "default" else round(
            float(args.set) * 100)
        if cents is not None and cents <= 0:
            print("a ceiling of zero or less would refuse every transfer; "
                  "if that is the intent, stop the poller instead.",
                  file=sys.stderr)
            return 2
        conn.execute("UPDATE gateways SET aft_daily_cents = ? "
                     "WHERE client_id = ?", (cents, args.client_id))
        conn.commit()
        shown = ("the default" if cents is None
                 else f"{cents / 100:,.2f}")
        print(f"{args.client_id}: daily AFT ceiling set to {shown}.")

    for (client_id,) in rows:
        limit = aft_daily_limit(conn, client_id)
        spent = aft_spent_today(conn, client_id)
        own = conn.execute("SELECT aft_daily_cents FROM gateways "
                           "WHERE client_id = ?", (client_id,)).fetchone()[0]
        source = "its own" if own is not None else "the default"
        left = max(0, limit - spent)
        print(f"  {client_id}: {spent / 100:,.2f} of {limit / 100:,.2f} used "
              f"today, {left / 100:,.2f} left ({source})")
    if any(conn.execute("SELECT aft_daily_cents FROM gateways "
                        "WHERE client_id = ?", (c,)).fetchone()[0] is None
           for (c,) in rows):
        print(f"\nThe default is {DEFAULT_AFT_DAILY_CENTS / 100:,.2f} and is "
              "a PLACEHOLDER -- nobody has decided what a day's AFT should "
              "be worth on this floor. Set one per machine with --set.")
    return 0


def cmd_recovery_status(args) -> int:
    """May the floor open? One question, answered per gateway."""
    conn = open_db(args.db)
    now = datetime.datetime.now(datetime.timezone.utc)
    rows = conn.execute(
        "SELECT client_id, last_heartbeat, last_money_depth, "
        "last_queue_depth, last_depth_at FROM gateways "
        "WHERE retired_at IS NULL ORDER BY client_id"
    ).fetchall()
    # A RETIRED gateway is not waited for. LAB-PENDING 34: one that will
    # never report again blocked this answer for ever, and the only way
    # out was to pretend it had reported. `retire` is the way to say so --
    # but they are NAMED here, every time, because "it will never report"
    # is a claim somebody made and the floor is about to open on it.
    retired = conn.execute(
        "SELECT client_id, retired_at, retired_reason, last_money_depth "
        "FROM gateways WHERE retired_at IS NOT NULL ORDER BY client_id"
    ).fetchall()
    for client_id, when, why, money in retired:
        owed = (f" It last reported {money:,} money row(s) NOT delivered: "
                "those tickets are not in this server's records."
                if money else "")
        print(f"  RETIRED  {client_id}: not waited for (retired {when}: "
              f"{why}).{owed}")
    if retired:
        print()
    if not rows:
        print("no commissioned gateways in service.")
        return 0

    clear, waiting, silent, unknown = [], [], [], []
    for client_id, beat, money, queue, at in rows:
        age = None
        if at:
            try:
                age = (now - datetime.datetime.fromisoformat(at)).total_seconds()
            except ValueError:
                age = None
        if money is None or age is None:
            unknown.append((client_id, beat))
        elif age > args.max_age_s:
            silent.append((client_id, age, money))
        elif money > 0:
            waiting.append((client_id, money, queue))
        else:
            clear.append((client_id, queue))

    print(f"{len(rows)} commissioned gateway(s)\n")
    for client_id, queue in clear:
        behind = f", {queue:,} other row(s) still draining" if queue else ""
        print(f"  CLEAR    {client_id}: no money rows waiting{behind}")
    for client_id, money, queue in waiting:
        print(f"  WAITING  {client_id}: {money:,} money row(s) still to come "
              f"(of {queue:,} total)")
    for client_id, age, money in silent:
        print(f"  SILENT   {client_id}: last said anything {age/60:.1f} min "
              f"ago; its {money:,} money row(s) cannot be confirmed")
    for client_id, beat in unknown:
        seen = f"last heartbeat {beat}" if beat else "never connected"
        print(f"  UNKNOWN  {client_id}: has never reported a depth ({seen})")

    blocked = waiting + silent + unknown
    hundreds = -(-len(rows) // 100)
    backstop = hundreds * FLOOR_MINUTES_PER_100
    print()
    if not blocked:
        print(f"GATEWAYS CLEAR. All {len(clear)} report every money row "
              "delivered, so every ticket REDEEMED AT A MACHINE is known.")
        print()
        print("THAT IS NOT THE WHOLE FLOOR. A ticket PAID AT THE CASHDESK "
              "left no record on any gateway -- the EGM never saw it -- so "
              "this command cannot see it either. Before opening, confirm "
              "the cashdesk side is restored too: the CMS's own backup of "
              "paid validation numbers, and a scan of the stamped tickets "
              "paid since that backup was taken. Do that BEFORE "
              "`reissue-printed`, or it will re-open them as payable and "
              "the correction has to chase it.")
        return 0
    print(f"NOT SAFE TO OPEN — {len(blocked)} gateway(s) unconfirmed, "
          f"{len(clear)} clear.")
    print(f"Keep the floor out of play. The written backstop for "
          f"{len(rows)} machines is {hundreds} x {FLOOR_MINUTES_PER_100:g} = "
          f"{backstop:g} minutes from the start of recovery; this check is "
          "what lets you open sooner, or tells you not to open on time.")
    if silent or unknown:
        print("A gateway that never reports cannot be waited out. Either "
              "bring it back, or open the floor knowing that tickets "
              "printed at ITS machine may be redeemed twice.")
    return 1


def default_actor() -> str:
    """Who is typing, as best this machine can tell.

    getpass.getuser() reads the environment, so it is a CONVENIENCE and
    not an identity: anyone who can run this command can set USER. That is
    honest for a stand-in on somebody's laptop and would not be enough for
    a real CMS, where the actor comes from an authenticated session. The
    field exists so the question "who" has somewhere to live now, and so
    the schema does not have to change when the answer gets stronger.
    """
    try:
        return getpass.getuser()
    except Exception:                                   # noqa: BLE001
        return "unknown"


def cmd_edit_ticket(args) -> int:
    conn = open_db(args.db)
    service = Service(conn, load_seed(args.db))
    try:
        result = service.edit_ticket(
            args.number,
            amount_cents=(None if args.amount is None
                          else round(float(args.amount) * 100)),
            kind=args.kind, pool_id=args.pool_id,
            reopen=args.reopen, force=args.force,
            actor=args.actor or default_actor(), reason=args.reason)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    if not result["changes"]:
        print(f"...{result['number'][-6:]} already matches; nothing changed.")
        return 0
    print(f"...{result['number'][-6:]} is now {result['state']}:")
    for change in result["changes"]:
        print(f"    {change}")
    print("The paper, the machine and every meter are unchanged -- this is "
          "what the server will ALLOW when the number is next presented.")
    return 0


def _redemption_line(conn, number: str) -> str | None:
    """Where a ticket now stands, and which cabinet took it.

    Operator, 2026-11-28: "the server pulls all the data from gateways and
    learns which tickets were redeemed on which machines." Having learned
    it, the server has to be able to say it.
    """
    held = conn.execute(
        "SELECT state, amount_cents, redeemed_by, redeemed_db_instance_id, "
        "redeemed_epoch_id, redeemed_at FROM tickets "
        "WHERE validation_number = ?", (number,)).fetchone()
    if held is None:
        return None
    state, cents, by, instance, epoch, took_at = held
    line = f"now {state}"
    if cents is not None:
        line += f", {int(cents) / 100:,.2f}"
    if took_at:
        # THE MACHINE'S TIME, NOT THE SERVER'S. After a recovery
        # updated_at is when the replay landed; this is when the cabinet
        # actually took the ticket, which is the window surveillance has
        # to review.
        line += f", taken {took_at[:19].replace('T', ' ')}"
    if not by:
        return line
    where = ""
    if instance is not None and epoch is not None:
        machine = conn.execute(
            "SELECT asset_number, serial_number FROM machine_epochs "
            "WHERE db_instance_id = ? AND epoch_id = ?",
            (instance, epoch)).fetchone()
        if machine and (machine[0] or machine[1]):
            where = f", asset {machine[0]} / serial {machine[1]}"
    return line + f" at {by}{where}"


def cmd_ticket_history(args) -> int:
    """Every recorded change to one ticket, oldest first."""
    conn = open_db(args.db)
    number = normalise_number(args.number)
    rows = conn.execute(
        "SELECT at, action, actor, reason, field, old_value, new_value, host "
        "  FROM ticket_audit WHERE validation_number = ? ORDER BY id",
        (number,)).fetchall()
    if not rows:
        # An empty history is not proof of an untouched ticket: the table
        # was added 2026-11-13 and anything changed before that left only
        # the note column. Say so rather than implying a clean record.
        held = conn.execute("SELECT state, amount_cents, note FROM tickets "
                            "WHERE validation_number = ?", (number,)).fetchone()
        if held is None:
            print(f"...{number[-6:]} is not in the tickets table.")
            return 2
        print(f"...{number[-6:]} has no audit rows. The table was added on "
              "2026-11-13; anything changed before then is only in the "
              "ticket's note:")
        print("   " + (held[2] or "(nothing recorded)").replace("\n", "\n   "))
        where = _redemption_line(conn, number)
        if where:
            print(f"   {where}")
        return 0
    print(f"...{number[-6:]} — {len(rows)} recorded change(s)")
    where = _redemption_line(conn, number)
    if where:
        print(f"   {where}")
    for at, action, actor, reason, field, old, new, host in rows:
        what = (f"{field}: {old} -> {new}" if field
                else "created")
        print(f"  {at}  {action:<5}  {what}")
        print(f"      by {actor} on {host}: {reason}")
    return 0


# A MACHINE'S AFT CEILING FOR ONE DAY, HELD BY THE SERVER.
#
# The gateway's own caps (AFT_PUSH_MAX_TOTAL_CENTS and friends) live in
# PollState, so a poller restart clears them. That bounds an ACCIDENT --
# a loop, a stuck script -- and nothing else: anything able to restart
# the poller can spend the allowance again. Operator, 2026-11-28: "let's
# move the limit server-side, per machine per day."
#
# This one survives a gateway restart because the server never forgot.
# The gateway keeps its caps as a backstop for a server that is wrong.
#
# THE DEFAULT IS A PLACEHOLDER, not a recommendation. Nobody has decided
# what a day's AFT should be worth on this floor; `aft-limit` sets it per
# machine and this is only what applies until somebody does.
DEFAULT_AFT_DAILY_CENTS = 500_000


def aft_daily_limit(conn, client_id: str) -> int:
    row = conn.execute("SELECT aft_daily_cents FROM gateways "
                       "WHERE client_id = ?", (client_id,)).fetchone()
    if row is None or row[0] is None:
        return DEFAULT_AFT_DAILY_CENTS
    return int(row[0])


def aft_spent_today(conn, client_id: str, *, now=None) -> int:
    """Cents sent to this machine today that were NOT refused.

    Counts what the server QUEUED, less what the gateway reported the
    machine turning away. A transfer whose outcome is unknown, or that
    FAILED mid-exchange, still counts: §8.3's own advice on a broken
    exchange is that it "may or may not have landed", and a limit that
    assumes the generous reading of that is not a limit.

    Keyed on client_id. §10.5 makes that one machine -- "one machine, one
    gateway is a database constraint" -- but a cabinet whose gateway is
    SWAPPED mid-day starts a fresh allowance under the new client_id.
    That is visible in `machines` and is the honest limit of keying on
    the thing the push is addressed to.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    spent = 0
    for (detail,) in conn.execute(
            "SELECT detail FROM commands WHERE client_id = ? "
            "AND kind = 'aft_transfer' AND created_at >= ?",
            (client_id, now.date().isoformat())):
        try:
            payload = json.loads(detail)
        except (TypeError, ValueError):
            continue
        total = sum(int(payload.get(k) or 0) for k in
                    ("cashable_cents", "restricted_cents",
                     "nonrestricted_cents"))
        if total <= 0:
            continue
        state, _text = _aft_gateway_answer(conn, payload.get("transfer_id"))
        if state == "refused":
            continue                 # the machine never took it
        spent += total
    return spent


def cmd_push_aft(args) -> int:
    """Queue an AFT credit push to a gateway's EGM.

    This replaces a hand-written script the operator was given on
    2026-11-12, which created its own `server_aft_queue` table, inserted a
    row and printed "[+] Successfully queued AFT transfer". Nothing read
    that table, and §10.2 had no AFT message type at all, so the transfer
    could not have reached a machine by any path. The success line was
    reporting a local INSERT -- an absence rendered as a measurement, in a
    tool rather than in the gateway.

    It also stored the amount as str(float). Money is integer cents
    everywhere else in this project for the reason floats are never used
    for money, and the wire carries cents.
    """
    conn = open_db(args.db)
    if not conn.execute("SELECT 1 FROM gateways WHERE client_id = ?",
                        (args.client_id,)).fetchone():
        print(f"{args.client_id} is not commissioned.", file=sys.stderr)
        return 2
    amounts = {"cashable": round(float(args.cashable or 0) * 100),
               "restricted": round(float(args.restricted or 0) * 100),
               "nonrestricted": round(float(args.nonrestricted or 0) * 100)}
    total = sum(amounts.values())
    if total <= 0:
        print("nothing to transfer: give --cashable, --restricted or "
              "--nonrestricted", file=sys.stderr)
        return 2
    if any(v < 0 for v in amounts.values()):
        print("a transfer moves money ONTO the machine; amounts are "
              "positive. §8.3 transfers OUT are a different transfer type "
              "and this stand-in does not issue them.", file=sys.stderr)
        return 2
    if amounts["restricted"] and args.pool_id <= 0:
        # §8.3: restricted credits belong to a promotional pool, and a
        # machine holds credits from ONE pool at a time. Pool 0 against an
        # existing restricted balance is refused by the cabinet, so a
        # transfer queued without one is a trip to the floor wasted.
        print("--restricted needs --pool-id (§8.3: restricted credits carry "
              "a pool, and a machine holds one pool at a time)",
              file=sys.stderr)
        return 2
    limit = aft_daily_limit(conn, args.client_id)
    spent = aft_spent_today(conn, args.client_id)
    if spent + total > limit:
        print(f"REFUSED: {args.client_id} has had {spent / 100:,.2f} today "
              f"and its daily ceiling is {limit / 100:,.2f}. This transfer "
              f"of {total / 100:,.2f} would take it to "
              f"{(spent + total) / 100:,.2f}.\n"
              f"  {max(0, limit - spent) / 100:,.2f} is left today. The "
              "ceiling is held HERE, so restarting the gateway does not "
              "reset it; `aft-limit` changes it for this machine.",
              file=sys.stderr)
        return 2
    payload = {"transfer_id": str(uuid.uuid4()),
               "cashable_cents": amounts["cashable"],
               "restricted_cents": amounts["restricted"],
               "nonrestricted_cents": amounts["nonrestricted"],
               "pool_id": args.pool_id,
               "expiration": args.expiration,
               "queued_at": utc_now()}
    conn.execute(
        "INSERT INTO commands (created_at, client_id, kind, detail) "
        "VALUES (?, ?, 'aft_transfer', ?)",
        (utc_now(), args.client_id, json.dumps(payload)))
    conn.commit()
    print(f"queued AFT {payload['transfer_id']} for {args.client_id}: "
          + ", ".join(f"{v / 100:,.2f} {k.replace('_cents', '')}"
                      for k, v in payload.items()
                      if k.endswith("_cents") and v))
    print("The running service sends it when that gateway is connected. "
          "THE GATEWAY WILL REFUSE IT unless its poller was started with "
          "--allow-server-aft. Watch `status`, and the gateway's "
          "lab_auto_actions rows, for what the machine said.")
    return 0


def cmd_retire(args) -> int:
    """Take a gateway out of service, on purpose.

    For a gateway that is gone and staying gone: scrapped, replaced, or a
    test identity that is finished. The server stops expecting it -- no
    hourly "rotation missed", not waited for by `recovery-status` -- and
    removes its key, so the box cannot rejoin by being plugged in.

    NOT for a gateway that is still on a machine. One that is retired
    while it is polling goes on printing tickets from its pool and can no
    longer report them: each is recognised by number, its amount is never
    learned, and it has to be settled by hand. So a gateway seen in the
    last two minutes is refused without --force.
    """
    conn = open_db(args.db)
    service = Service(conn, bytes(32))
    row = conn.execute(
        "SELECT last_seen_at, retired_at, last_money_depth FROM gateways "
        "WHERE client_id = ?", (args.client_id,)).fetchone()
    if row is None:
        print(f"{args.client_id} is not a gateway this server knows.",
              file=sys.stderr)
        return 2
    seen, already, money = row
    if already:
        print(f"{args.client_id} was already retired {already}.")
        return 0
    when = machine.parse_time(seen)
    recently = (when is not None and (datetime.datetime.now(
        datetime.timezone.utc) - when).total_seconds() < 120)
    if recently and not args.force:
        print(f"{args.client_id} was seen {seen}, less than two minutes "
              "ago: it is CONNECTED. Retiring a gateway that is still on a "
              "machine leaves the tickets it prints from now on impossible "
              "to redeem without a person. Unplug it first, or pass --force "
              "if that is understood.", file=sys.stderr)
        return 2
    service.retire(args.client_id, args.reason)
    print(f"{args.client_id} is retired: {args.reason}")
    print("  - its key is removed; it cannot reconnect")
    print("  - no more alerts about it, and `recovery-status` does not wait "
          "for it")
    print("  - everything it sent is kept; tickets it printed AND reported "
          "are redeemed as before")
    print("  - a number from its pool with no printed-ticket record behind "
          "it is still recognised and still REFUSED: a pool number is not "
          "money until the machine's record of the ticket has arrived")
    if money:
        print(f"  - NOTE: it last reported {money:,} money row(s) it had not "
              "delivered. Those tickets are NOT in this server's records and "
              "now never will be from this gateway.")
    print(f"To bring it back:  python -m gateway.service --db {args.db} "
          f"commission {args.client_id} --server-host <this server>")
    return 0


def cmd_rotate_key(args) -> int:
    """Replace a gateway's key from here, with nothing typed anywhere.

    For a key that is working but should no longer be trusted: it was
    seen, it reached a chat, or it is simply old. The two ends derive the
    new one (gateway/rotation.py); it is never sent. A gateway whose key
    was REMOVED cannot be rotated -- it cannot connect to be asked -- and
    has to be commissioned.
    """
    conn = open_db(args.db)
    service = Service(conn, bytes(32))
    if service.key_for(args.client_id) is None:
        print(f"{args.client_id} is not commissioned, or its key has been "
              "removed. Rotation needs a working key to authenticate the "
              "exchange; `commission` it instead.", file=sys.stderr)
        return 2
    conn.execute("INSERT INTO commands (created_at, client_id, kind) "
                 "VALUES (?, ?, 'rotate_key')", (utc_now(), args.client_id))
    conn.commit()
    print(f"queued. The running service starts the exchange with "
          f"{args.client_id} within a second if it is connected, and when "
          "it next connects if not. A key_rotated alert follows once both "
          "ends are on the new key; until then the old one still works.")
    return 0


def cmd_replace_pool(args) -> int:
    conn = open_db(args.db)
    if not conn.execute("SELECT 1 FROM gateways WHERE client_id = ?",
                        (args.client_id,)).fetchone():
        print(f"{args.client_id} is not commissioned.", file=sys.stderr)
        return 2
    conn.execute("INSERT INTO commands (created_at, client_id, kind) "
                 "VALUES (?, ?, 'replace_pool')", (utc_now(), args.client_id))
    conn.commit()
    print(f"queued. The running service sends POOL_REPLACE to {args.client_id} "
          "within a second if it is connected, and when it next connects if "
          "not. `status` shows the acknowledgement.")
    return 0


def cmd_known_machines(args) -> int:
    """The cabinets on this floor: list them, add one, take one off.

    A gateway that moves to a cabinet on this list keeps its key. A
    gateway that reports a cabinet NOT on it loses its key. So adding a
    serial here, before a gateway is carried to a new cabinet, is the
    third way to make that move safe, beside `commission` and
    `expect-move` -- and the one to use when a cabinet is new to the
    floor and several gateways may visit it.
    """
    conn = open_db(args.db)
    service = Service(conn, bytes(32))
    if args.add:
        if not args.add.strip().strip("0"):
            print("A blank or all-zero serial is not a cabinet.", file=sys.stderr)
            return 2
        added = service.know_machine(args.add, "added by hand")
        print(f"{args.add.strip()} " + ("is now on the floor's list."
              if added else "was already on the list."))
        return 0
    if args.remove:
        if not service.forget_machine(args.remove):
            print(f"{args.remove.strip()} is not on the list.", file=sys.stderr)
            return 2
        print(f"{args.remove.strip()} is off the list. A gateway that is ON "
              "it now is not disturbed; one that MOVES to it loses its key.")
        return 0
    rows = conn.execute(
        "SELECT serial_number, first_known_at, how, client_id "
        "FROM known_machines ORDER BY first_known_at, serial_number").fetchall()
    print("MACHINES ON THIS FLOOR (a gateway moving to one of these keeps "
          "its key)")
    if not rows:
        print("  (none yet: the first cabinet a commissioned gateway reports "
              "is added)")
    for serial, when, how, cid in rows:
        on_it = [g for (g,) in conn.execute(
            "SELECT client_id FROM gateways WHERE bound_serial = ? "
            "AND hmac_key <> ''", (serial,))]
        print(f"  serial {serial}  since {when}  ({how}"
              + (f", by {cid}" if cid else "") + ")"
              + (f"  <- {', '.join(on_it)} is on it" if on_it else ""))
    return 0


EXPECT_MOVE_MAX_MINUTES = 240.0


def cmd_expect_move(args) -> int:
    """Authorise one move for one gateway, from the server.

    Since 2026-11-30 a gateway that turns up on a different cabinet loses
    its key. That is right for a stolen gateway and heavy for a technician
    swapping two for a diagnostic. This is the person at the server saying
    beforehand: this one is about to move, and it is us.
    """
    conn = open_db(args.db)
    # No pool is signed here, so the signing key is not read: a move can
    # be authorised from a copy of the database that does not carry it.
    service = Service(conn, bytes(32))
    if service.key_for(args.client_id) is None:
        print(f"{args.client_id} is not commissioned, or its key has been "
              "removed. `commission` it; a move cannot be authorised for a "
              "gateway that has no key.", file=sys.stderr)
        return 2
    if args.cancel:
        service.cancel_move(args.client_id)
        print(f"withdrawn. {args.client_id} loses its key if it turns up on "
              "another cabinet.")
        return 0
    if not 1 <= args.minutes <= EXPECT_MOVE_MAX_MINUTES:
        print(f"--minutes is from 1 to {EXPECT_MOVE_MAX_MINUTES:g}.",
              file=sys.stderr)
        return 2
    until = service.expect_move(args.client_id, args.minutes)
    on = service.machine_of(args.client_id)
    print(f"{args.client_id} may move ONCE in the next {args.minutes:g} "
          f"minutes (until {until}).")
    print(f"It is on {machine.describe(on) if on else 'no machine yet'}. "
          "This is only needed for a cabinet that is NOT on the floor's "
          "list (`known-machines`): a move to a listed cabinet keeps the "
          "key anyway and does not use this up. The first unlisted cabinet "
          "it reports is accepted, listed, and becomes the one it is bound "
          "to; another unlisted one after that removes its key.")
    print("Swapping two gateways needs this for BOTH. Nothing is needed on "
          "the gateway. The move is recorded as a machine_move_authorised "
          "alert; if the time passes unused, nothing happens and the "
          "authorisation is gone.")
    return 0


def cmd_release(args) -> int:
    """The releases this server can send to gateways: add, list, remove.

    `add` takes a CHECKOUT of the gateway's code (a folder) and packs it,
    or an archive already packed by this command elsewhere. Point it at
    the PUBLIC repository's checkout: everything in the folder is sent,
    and a gateway should be sent what a gateway runs.
    """
    conn = open_db(args.db)
    if args.action == "list":
        rows = conn.execute("SELECT version, added_at, size, sha256, source "
                            "FROM releases ORDER BY added_at").fetchall()
        print("RELEASES this server can send (`update <gateway> <version>`)")
        if not rows:
            print("  (none: `release add <checkout folder>`)")
        for version, added, size, digest, source in rows:
            running = [cid for cid, hb in conn.execute(
                "SELECT client_id, last_heartbeat FROM gateways")
                if hb and json.loads(hb).get("release") == version]
            print(f"  {version}  {size / 1024:.0f} KiB  added {added}  "
                  f"sha256 {digest[:12]}...  from {source or '?'}"
                  + (f"  <- running on {', '.join(running)}" if running else ""))
        return 0
    if not args.target:
        print(f"`release {args.action}` needs "
              + ("a folder or an archive." if args.action == "add"
                 else "a version."), file=sys.stderr)
        return 2
    if args.action == "remove":
        gone = conn.execute("DELETE FROM releases WHERE version = ?",
                            (args.target,)).rowcount
        conn.commit()
        if not gone:
            print(f"no release {args.target!r}.", file=sys.stderr)
            return 2
        print(f"removed {args.target}. Gateways already running it are not "
              "affected; it can no longer be sent.")
        return 0
    service = Service(conn, load_seed(args.db))
    source = Path(args.target)
    version = None
    try:
        if source.is_dir():
            probe = release.pack(source, "probe")
            stamp = datetime.datetime.now().strftime("%Y.%m.%d")
            version = args.version or (
                f"{stamp}-{hashlib.sha256(probe).hexdigest()[:7]}")
            data = release.pack(source, version)
        elif source.is_file():
            if not args.version:
                print("An archive needs --version: the name it was packed "
                      "under.", file=sys.stderr)
                return 2
            version, data = args.version, source.read_bytes()
        else:
            print(f"{source} is neither a folder nor a file.", file=sys.stderr)
            return 2
        # Unpacked once here, into nothing, BEFORE it is kept: an archive
        # a gateway would refuse is refused on the server instead.
        with tempfile.TemporaryDirectory() as scratch:
            release.unpack(data, Path(scratch) / "check", version)
        manifest = service.add_release(version, data, str(source))
    except (release.ReleaseError, ValueError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    print(f"release {manifest['version']} is held and signed: "
          f"{manifest['size'] / 1024:.0f} KiB, sha256 {manifest['sha256']}")
    print("Send it to ONE gateway first and watch it, then the rest:")
    print(f"  python -m gateway.service --db {args.db} update <gateway> "
          f"{manifest['version']}")
    return 0


def cmd_restart(args) -> int:
    """Restart a gateway's poller, its client, or both, from here.

    For a gateway that is CONNECTED and misbehaving: a poller that is
    running and reading nonsense, or stuck. It happens at once, whatever
    the machine is doing -- a poller in that state cannot be trusted
    about credits, so nothing waits on them.

    WHAT THIS CANNOT DO: reach a gateway whose client is not connected.
    The request travels through the client. A gateway that is off the
    network, or whose client has died, is restarted by systemd on the
    gateway (both units have Restart=always) or by a person, not from
    here. `status` shows "last seen"; if that is not seconds ago, this
    command will sit in the queue until the gateway comes back.
    """
    conn = open_db(args.db)
    service = Service(conn, bytes(32))
    if service.key_for(args.client_id) is None:
        print(f"{args.client_id} is not commissioned, or its key has been "
              "removed.", file=sys.stderr)
        return 2
    services = ["poller", "client"] if args.what == "both" else [args.what]
    conn.execute("INSERT INTO commands (created_at, client_id, kind, detail) "
                 "VALUES (?, ?, 'restart', ?)",
                 (utc_now(), args.client_id,
                  json.dumps({"services": services}, sort_keys=True)))
    conn.commit()
    print(f"queued: restart the {' and the '.join(services)} on "
          f"{args.client_id}, at once.")
    print("It is sent within a second if that gateway is connected. Expect "
          "restart_done in the `serve` window and in `status` about ten "
          "seconds later, or restart_failed / restart_refused with the "
          "reason."
          + (" The gateway disconnects and reconnects in between: that is "
             "the client restarting." if "client" in services else ""))
    if "poller" in services:
        print("NOTE: a cashout in progress at the moment the poller "
              "restarts may become a handpay.")
    return 0


UPDATE_WAIT_MAX_MINUTES = 720.0


def cmd_update(args) -> int:
    """Tell a gateway to move to a release this server holds.

    The gateway checks the server's signature before it fetches anything,
    fetches the pieces over the link it already has, and hands the
    archive to a root-owned step on the gateway that checks it again,
    installs it, restarts the poller and the client, and goes back to the
    previous release by itself if they do not stay up.

    By default it waits for the machine to hold no credits, as
    maintenance does: installing restarts the poller, and a cashout that
    lands during a restart can become a handpay. `--now` does not wait.
    """
    conn = open_db(args.db)
    service = Service(conn, bytes(32))
    if service.key_for(args.client_id) is None:
        print(f"{args.client_id} is not commissioned, or its key has been "
              "removed.", file=sys.stderr)
        return 2
    if service.release_manifest(args.version) is None:
        print(f"This server holds no release {args.version!r}. `release "
              "list` shows what it holds.", file=sys.stderr)
        return 2
    if not 0 <= args.wait_for_zero <= UPDATE_WAIT_MAX_MINUTES:
        print(f"--wait-for-zero is in minutes, 0 to "
              f"{UPDATE_WAIT_MAX_MINUTES:g}.", file=sys.stderr)
        return 2
    options = {"version": args.version, "now": bool(args.now),
               "wait_for_zero_s": 0 if args.now else int(args.wait_for_zero * 60)}
    conn.execute("INSERT INTO commands (created_at, client_id, kind, detail) "
                 "VALUES (?, ?, 'update', ?)",
                 (utc_now(), args.client_id, json.dumps(options, sort_keys=True)))
    conn.commit()
    print(f"queued: {args.client_id} -> release {args.version}, "
          + ("installed as soon as it has arrived, WHATEVER the machine is "
             "doing." if args.now else
             f"installed when the machine holds no credits (it waits up to "
             f"{args.wait_for_zero:g} min, then gives up and keeps the "
             "release for the next time you ask)."))
    print("Alerts to expect, in the `serve` window and in `status`: "
          "update_staged (it has the release), update_waiting (credits on "
          "the machine), then update_done with the version it is running, "
          "or update_failed / update_refused with the reason. `status` "
          "shows each gateway's running release.")
    if args.now:
        print("NOTE: --now restarts the poller at once. A cashout in "
              "progress at that moment may become a handpay.")
    return 0


def cmd_maintain(args) -> int:
    """Ask a gateway to prune and reclaim NOW, instead of at its timer.

    The gateway is headless; this and its own 03:45/15:45 timer are the
    only two things that can start the job. What is asked for is two
    switches. The gateway decides everything else, and may refuse.
    """
    conn = open_db(args.db)
    if not conn.execute("SELECT 1 FROM gateways WHERE client_id = ?",
                        (args.client_id,)).fetchone():
        print(f"{args.client_id} is not commissioned.", file=sys.stderr)
        return 2
    wait_min = getattr(args, "wait_for_zero", 0) or 0
    if not 0 <= wait_min <= 720:
        print("--wait-for-zero is in minutes, from 0 to 720.", file=sys.stderr)
        return 2
    if wait_min and args.ignore_credits:
        print("--wait-for-zero and --ignore-credits contradict each other.",
              file=sys.stderr)
        return 2
    options = {"prune_acked": not args.no_prune,
               "require_zero_credits": not args.ignore_credits}
    if wait_min:
        options["wait_for_zero_s"] = int(wait_min * 60)
    below_mb = getattr(args, "repeat_min_freed_mb", 0) or 0
    if not 0 <= below_mb <= 100000:
        print("--repeat-min-freed-mb is in megabytes, 0 or more.", file=sys.stderr)
        return 2
    if below_mb:
        options["repeat_min_freed_bytes"] = int(below_mb * 1_000_000)
    conn.execute("INSERT INTO commands (created_at, client_id, kind, detail) "
                 "VALUES (?, ?, 'maintain', ?)",
                 (utc_now(), args.client_id, json.dumps(options, sort_keys=True)))
    conn.commit()
    print(f"queued for {args.client_id}: "
          + ("prune acknowledged rows, then reclaim space"
             if options["prune_acked"] else "reclaim space only (no prune)")
          + ("; ONLY if the machine holds zero credits."
             if options["require_zero_credits"]
             else "; EVEN IF the machine holds credits."))
    if wait_min:
        print(f"If the machine holds credits, the gateway answers "
              f"maintenance_waiting, holds the request for up to {wait_min:g} "
              "min, and starts the run by itself when credits read zero. If "
              "they never do, it answers maintenance_deferred at the end.")
    if below_mb:
        print(f"The gateway runs it again, up to ten times, while each run "
              f"shrinks the database file by at least {below_mb:g} MB. Every "
              "run checks the credits again. One alert at the end gives the "
              "total.")
    print("The running service sends it within a second if the gateway is "
          "connected. The run takes up to two minutes; the result arrives in "
          "the `serve` window and under ALERTS in `status` as "
          "maintenance_done, maintenance_deferred, maintenance_failed or "
          "maintenance_refused.")
    if not options["require_zero_credits"]:
        print("NOTE: without the credit gate, a cashout that lands while the "
              "database is busy can run out its ten seconds and become a "
              "handpay. Fine in the lab; not on a floor.")
    return 0


def describe_maintenance(m) -> str:
    """One line answering "is this gateway's database being looked after".

    Added 2026-11-26 with the heartbeat field (A52). The field existed for a
    day without this, which made it useless: the gateway reported that nobody
    had enabled its maintenance timer and the server printed everything
    except that.

    The four timer states are kept apart deliberately. 'absent' is the
    2026-11-26 failure -- six days, no timer installed, 80 MB -> 353 MB, and
    a gateway that looked healthy in every other line of this report. null is
    NOT that: it means the gateway could not ask systemd, and printing it as
    absent would send somebody to re-install a timer that is already running.
    """
    if not isinstance(m, dict):
        return ("maintenance: not reported (a gateway client older than "
                "2026-11-26)")
    timer, unit = m.get("timer"), m.get("timer_unit") or "its timer"
    since, outcome = m.get("since_done_h"), m.get("last_attempt_outcome")

    if m.get("last_done_at") is None:
        ran = "NEVER COMPLETED a run"
    elif since is None:
        ran = f"last completed {m['last_done_at']}"
    elif since < 48:
        ran = f"last completed {since:.1f}h ago"
    else:
        ran = f"LAST COMPLETED {since / 24:.1f} DAYS AGO"

    if timer == "absent":
        return (f"maintenance: *** {unit} IS NOT INSTALLED *** -- nothing "
                f"schedules pruning on this gateway and its database grows "
                f"unbounded; {ran}")
    if timer == "inactive":
        return (f"maintenance: {unit} is installed but NOT RUNNING; {ran}")
    if timer is None:
        return (f"maintenance: timer state unknown -- this gateway could not "
                f"ask systemd, which is not the same as no timer; {ran}")

    note = ""
    if outcome == "deferred":
        note = " (last attempt DEFERRED: the machine held credits)"
    return f"maintenance: {unit} active, {ran}{note}"


def _aft_gateway_answer(conn, transfer_id) -> tuple:
    """The GATEWAY's own answer to a pushed AFT: (state, the text verbatim).

    `commands.state` only ever says what the SERVER did: 'pending' until a
    gateway connects, then 'sent' forever. It cannot say what the machine
    answered, and for months it read `[sent]` for transfers the cabinet had
    declined. Operator, 2026-11-26, after a 0x87: "AFT didn't land."

    READ FROM lab_auto_actions, AND THE FIRST VERSION OF THIS DID NOT.

    It read the gateway's `host_requests` row, on the reasoning that the
    poller finishes that row with a state and a reason, the client drains
    it, and it lands in `ingest` -- so nothing new needed sending. **That
    was wrong twice over, and hardware found it within minutes:** every
    command printed `gateway: pending`, including ones whose money had
    demonstrably landed.

      1. The drain selects `WHERE synced_at IS NULL`, sends, then stamps
         synced_at. A row travels EXACTLY ONCE, in whatever state it held
         at that instant. host_requests rows are created 'pending' and
         finished later, and the client drains every second, so it
         reliably catches them pending and the final state never leaves
         the gateway.
      2. Clearing synced_at on finish would not help. The ingest upsert is
         deliberately append-only -- "a re-sent row changes nothing
         (§11.1)" -- so the server would discard the finished content on
         principle. **A state that changes after creation cannot be
         carried by an append-only ingest.**

    lab_auto_actions is append-only BY NATURE: one row per action, written
    once, with the outcome already in it. That is why it has carried the
    real answer all along -- `status 0x00 SUCCESSFUL`, `status 0x87
    FAILED: ...`, `REFUSED: inside the 120.0s minimum interval` -- while
    the row this function used to read said `pending`.

    THE TEXT IS RETURNED VERBATIM, not re-worded. It was written for a
    person to act on and it already names the remedy; re-deriving a
    category from it would be a third chance to lose the reason.

    Returns (None, None) when no answer has arrived, which is a real state
    and not an error: a queued transfer the gateway has not reached yet.
    """
    if not transfer_id:
        return None, None
    row = conn.execute(
        "SELECT row_json FROM ingest WHERE table_name = 'lab_auto_actions' "
        "   AND row_json LIKE ? ORDER BY row_id DESC LIMIT 1",
        (f"%{transfer_id}%",)).fetchone()
    if row is None:
        return None, None
    try:
        parsed = json.loads(row[0])
    except (ValueError, TypeError):
        return None, None
    if not isinstance(parsed, dict):
        return None, None
    text = parsed.get("outcome")
    if not text:
        return None, None
    text = str(text)
    if text.startswith("status 0x00"):
        state = "done"
    elif text.startswith("REFUSED"):
        state = "refused"
    elif "FAILED" in text:
        state = "failed"
    else:
        state = "answered"
    return state, text


def cmd_status(args) -> int:
    conn = open_db(args.db)
    service = Service(conn, load_seed(args.db))
    print("GATEWAYS")
    for cid, seen, src, hb, epoch in conn.execute(
            "SELECT client_id, last_seen_at, last_source, last_heartbeat, "
            "reported_epoch FROM gateways WHERE retired_at IS NULL "
            "ORDER BY client_id"):
        beat = json.loads(hb) if hb else {}
        pool = beat.get("pool_status") or {}
        egm = beat.get("egm_status") or {}
        print(f"  {cid}: last seen {seen or 'never'} from {src or '-'}")
        on = service.machine_of(cid)
        print("    on " + (machine.describe_stay(
            service.stay(on.get("db_instance_id"), on.get("id")))
            if on and service.stay(on.get("db_instance_id"), on.get("id"))
            else machine.describe(on)))
        if beat:
            print(f"    pool: {pool.get('available_ids')} available, epoch "
                  f"{pool.get('pool_epoch')}, low_water={pool.get('low_water')} "
                  f"(mark {pool.get('low_water_mark', 'not reported')}), "
                  f"used_24h={pool.get('used_24h', 'not reported')}")
            print(f"    release: {beat.get('release') or 'not reported'}")
            print(f"    egm online={egm.get('online')} sas={egm.get('sas_version')} "
                  f"queue_depth={beat.get('queue_depth')} "
                  f"credit_meter={beat.get('credit_meter')}")
            print("    " + describe_sas_link(beat.get("sas_link"), egm))
        until = service.move_allowed_until(cid)
        if until is not None:
            print(f"    ONE MOVE IS EXPECTED until {until.isoformat()}: this "
                  "gateway may turn up on another cabinet once without "
                  "losing its key. `expect-move --cancel` withdraws it.")
        key_row = service._key_row(cid)
        if key_row and key_row[0] and key_row[2] == "provisional":
            usable = service.keys_for(cid) is not None
            print("    KEY: PROVISIONAL (typed at commissioning), "
                  + (f"good until {key_row[3]}; replaced on first connection."
                     if usable else
                     f"EXPIRED {key_row[3]} without being used. `commission` "
                     "again for a fresh one."))
        elif key_row and key_row[1]:
            print("    KEY: a new one has been derived and is waiting for "
                  "the gateway to use it; the old one still works.")
        revoked = conn.execute(
            "SELECT revoked_at, revoked_reason FROM gateways WHERE client_id = ?",
            (cid,)).fetchone()
        if revoked and revoked[0]:
            print(f"    !! KEY REMOVED {revoked[0]}: {revoked[1]}.")
            print("       It cannot connect. `commission` it again to give "
                  "it a new key.")
            print("    " + describe_maintenance(beat.get("maintenance")))
        age = service.oldest_live_batch_age_hours(cid)
        print("    oldest live numbers: " + (
            f"nothing issued yet; its first pool will be "
            f"{service.pool_size(cid)}" if age is None else
            f"{age:.1f}h old, rotation at {POOL_ROTATION_HOURS:.0f}h will "
            f"issue {service.rotation_size(cid)} (max({MIN_REFILL}, used in "
            "24h))"))
    retired = conn.execute(
        "SELECT client_id, retired_at, retired_reason, last_seen_at "
        "FROM gateways WHERE retired_at IS NOT NULL ORDER BY client_id"
    ).fetchall()
    if retired:
        print("RETIRED GATEWAYS (out of service by decision; not expected, "
              "not alerted; `commission` brings one back)")
        for cid, when, why, seen in retired:
            print(f"  {cid}: retired {when} -- {why}; last seen "
                  f"{seen or 'never'}")
    # QUEUED COMMANDS. push-aft and replace-pool both say "queued" and
    # then nothing ever says whether the thing was sent -- so on
    # 2026-11-13 two AFT pushes sat pending with the gateway's client
    # down, and the only visible evidence was their absence at the far
    # end. A queue nobody can look at is a queue that swallows things.
    print("COMMANDS (newest first)")
    rows = conn.execute(
        "SELECT id, created_at, client_id, kind, state, detail "
        "FROM commands ORDER BY id DESC LIMIT ?", (args.limit,)).fetchall()
    if not rows:
        print("  (none)")
    for cmd_id, created, cid, kind, state, detail in rows:
        note = ""
        if state == "pending":
            note = ("  <- NOT SENT. Stays pending until that gateway's "
                    "`python3 -m gateway.client run` connects.")
        print(f"  {cmd_id:4d} {created} {cid} {kind} [{state}]{note}")
        if detail and kind in ("maintain", "update", "restart"):
            print(f"       {detail}")
        if detail and kind == "aft_transfer":
            try:
                d = json.loads(detail)
                print("       " + ", ".join(
                    f"{d[k] / 100:,.2f} {k[:-6]}" for k in
                    ("cashable_cents", "restricted_cents",
                     "nonrestricted_cents") if d.get(k))
                    + (f", pool {d['pool_id']}" if d.get("pool_id") else ""))
                # WHAT THE MACHINE SAID, not what we did with the request.
                answer, why = _aft_gateway_answer(conn, d.get("transfer_id"))
                if answer:
                    print(f"       gateway: {answer}"
                          + (f" -- {why}" if why else ""))
                elif state == "sent":
                    print("       gateway: no answer yet. 'sent' means the "
                          "server handed it over, NOT that the machine "
                          "took it.")
            except (ValueError, TypeError, KeyError):
                pass
    pending = sum(1 for r in rows if r[4] == "pending")
    if pending:
        print(f"  {pending} command(s) waiting for a gateway to connect. "
              "A queued command is not a delivered one.")
    print()

    print("POOL BATCHES (newest first)")
    for row in conn.execute(
            "SELECT client_id, pool_epoch, kind, created_at, acknowledged_at "
            "FROM pool_batches ORDER BY id DESC LIMIT ?", (args.limit,)):
        print(f"  {row[0]} epoch {row[1]} {row[2]:7s} created {row[3]} "
              f"acknowledged {row[4] or 'NOT YET'}")
    print("TICKETS")
    for state, count, cents in conn.execute(
            "SELECT state, COUNT(*), COALESCE(SUM(amount_cents), 0) FROM tickets "
            "GROUP BY state ORDER BY state"):
        print(f"  {state:22s} {count:5d}   {cents / 100:12.2f}")
    for row in conn.execute(
            "SELECT validation_number, state, amount_cents, kind, source, "
            "updated_at FROM tickets ORDER BY updated_at DESC LIMIT ?",
            (args.limit,)):
        print(f"    ...{row[0][-6:]} {row[1]:20s} "
              f"{'' if row[2] is None else row[2]:>8} {row[3]:13s} {row[4]:8s} {row[5]}")
    print("TICKET-IN (newest first)")
    for row in conn.execute(
            "SELECT at, client_id, validation_number, decision, transfer_code, "
            "reason, amount_cents, result_status FROM validation_log "
            "ORDER BY id DESC LIMIT ?", (args.limit,)):
        result = "no result yet" if row[7] is None else f"machine 0x{row[7]:02X}"
        print(f"  {row[0]} {row[1]} ...{(row[2] or '??????')[-6:]} {row[3]} "
              f"0x{row[4]:02X} {row[5]} -> {result}")
    print("INGESTED ROWS, BY MACHINE")
    for heading, tables in service.rows_by_machine(with_gateway=True):
        print(f"  {heading}")
        for table, count in tables:
            print(f"    {table:28s} {count}")
    print("ALERTS (newest first)")
    for row in conn.execute(
            "SELECT at, origin, client_id, kind, detail FROM alerts "
            "ORDER BY id DESC LIMIT ?", (args.limit,)):
        print(f"  {row[0]} [{row[1]}/{row[2] or '-'}] {row[3]}: {row[4]}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gateway.service",
        description="A laptop stand-in for the server-side gateway service "
        "(spec §11) and the ticket rules a gateway depends on (§12.1-12.2). "
        "LAB USE: it mints its own validation numbers.")
    parser.add_argument("--db", default="cms_standin.sqlite3",
                        help="the stand-in's own database (default %(default)s)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the database and the pool signing "
                   "key").set_defaults(func=cmd_init)

    c = sub.add_parser("commission", help="mint a gateway's HMAC key and print "
                       "the command to run on the gateway")
    c.add_argument("client_id")
    c.add_argument("--server-host", default=None,
                   help="this machine's address as the gateway reaches it")
    c.add_argument("--port", type=int, default=DEFAULT_PORT)
    c.add_argument("--pool-size", type=int, default=None,
                   help=f"numbers in this gateway's pool at first issue and "
                   f"at each rotation (default {POOL_CAPACITY})")
    c.set_defaults(func=cmd_commission)

    ps = sub.add_parser("pool-size", help="show or set what a full issue "
                        "gives one gateway, WITHOUT recommissioning it")
    ps.add_argument("client_id")
    ps.add_argument("size", type=int, nargs="?", default=None)
    ps.set_defaults(func=cmd_pool_size)

    s = sub.add_parser("serve", help="listen for gateways")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.add_argument("--auto-maintain-after", type=float, default=0,
                   metavar="HOURS",
                   help="queue a maintain for any connected gateway that has "
                        "not completed one for this long (0, the default: "
                        f"off; a sensible value is "
                        f"{DEFAULT_AUTO_MAINTAIN_AFTER_H:g}). The gateway's "
                        "own timer fires every 12h, so this is a safety net "
                        "for a timer that is absent, stopped or deferring, "
                        "not a replacement for it: a gateway with a working "
                        "timer never reaches the threshold. One gateway is "
                        "queued per sweep, which staggers a floor. The run "
                        "itself is the gateway's decision and it may refuse.")
    s.add_argument("--system-id", type=int, default=DEFAULT_SYSTEM_ID,
                   help="validation system ID for minted numbers, 1-99 "
                   "(default %(default)s; 0 means 'deny' in Table 15.8a)")
    s.set_defaults(func=lambda a: asyncio.run(serve(a)) or 0)

    t = sub.add_parser("add-ticket", help="enter a ticket by hand (a "
                       "cashdesk-issued ticket, or old test media)")
    t.add_argument("number", help="18 digits; dashes are ignored")
    t.add_argument("--amount", required=True, help="in currency units, e.g. 25.00")
    t.add_argument("--kind", default="cashable", choices=sorted(ALLOW_CODES))
    t.add_argument("--pool-id", type=int, default=0,
                   help="restricted tickets only")
    t.add_argument("--actor", default=None,
                   help="who is doing this (default: this machine's user)")
    t.add_argument("--reason", default=None, help="why, for the audit trail")
    t.set_defaults(func=cmd_add_ticket)

    e = sub.add_parser("edit-ticket", help="re-value or re-open a ticket "
                       "already in the table (LAB: test media reuse)")
    e.add_argument("number", help="18 digits; dashes are ignored")
    e.add_argument("--amount", default=None,
                   help="new value in currency units, e.g. 91.92")
    e.add_argument("--kind", default=None, choices=sorted(ALLOW_CODES))
    e.add_argument("--pool-id", type=int, default=None,
                   help="restricted tickets only")
    e.add_argument("--reopen", action="store_true",
                   help="set the state back to Open so the number can be "
                        "presented again, clearing any lease and redeemer. "
                        "This is how a ticket the machine already redeemed "
                        "becomes reusable test media.")
    e.add_argument("--force", action="store_true",
                   help="edit even a Pending ticket, whose lease is live")
    e.add_argument("--actor", default=None,
                   help="who is doing this (default: this machine's user)")
    e.add_argument("--reason", required=True,
                   help="REQUIRED. Why this ticket's value is changing. An "
                        "audit trail that records what changed and not why "
                        "answers the easy half of the question.")
    e.set_defaults(func=cmd_edit_ticket)

    h = sub.add_parser("ticket-history",
                       help="every recorded change to one ticket")
    h.add_argument("number", help="18 digits; dashes are ignored")
    h.set_defaults(func=cmd_ticket_history)

    pt = sub.add_parser("pay-ticket",
                        help="the cashdesk paid this ticket in cash; record "
                             "it so that no machine ever accepts it again")
    pt.add_argument("number", help="18 digits; dashes are ignored")
    pt.add_argument("--amount", default=None,
                    help="OPTIONAL, in currency units, e.g. 619.90. What gets "
                         "paid is this server's own figure -- the ledger is "
                         "definitive -- so this is only a check: pass it and "
                         "a disagreement pays nothing. Every payout is "
                         "cross-checked against the gateway's drained record "
                         "of what the machine printed, whether or not you "
                         "pass this.")
    pt.add_argument("--actor", default=None,
                    help="who is paying (default: this machine's user)")
    pt.add_argument("--reason", required=True,
                    help="REQUIRED. Why, for the audit trail.")
    pt.add_argument("--force", action="store_true",
                    help="pay a Pending or UNKNOWN_REDEMPTION ticket anyway, "
                         "having looked at the machine first. Never "
                         "overrides a ticket that is already Redeemed or "
                         "Paid -- that is the double payment this prevents.")
    pt.set_defaults(func=cmd_pay_ticket)

    al = sub.add_parser("aft-limit",
                        help="show or set a machine's AFT ceiling for one "
                             "day, held by this server so a gateway restart "
                             "cannot reset it")
    al.add_argument("client_id", nargs="?", default=None)
    al.add_argument("--set", default=None, metavar="AMOUNT",
                    help="new ceiling in currency units, e.g. 2500.00, or "
                         "the word 'default' to go back to the default")
    al.set_defaults(func=cmd_aft_limit)

    rf = sub.add_parser("refusals",
                        help="tickets this server refused lately, and where "
                             "each number came from")
    rf.add_argument("--minutes", type=float, default=20.0,
                    help="how far back to look (default: %(default)s)")
    rf.set_defaults(func=cmd_refusals)

    rs = sub.add_parser("recovery-status",
                        help="may the floor open? Whether every gateway has "
                             "delivered its money rows after a restore")
    rs.add_argument("--max-age-s", type=float, default=RECOVERY_SILENT_S,
                    help="a gateway silent for longer than this cannot be "
                         "confirmed, whatever it last said (default: "
                         "%(default)s)")
    rs.set_defaults(func=cmd_recovery_status)

    rp = sub.add_parser("reissue-printed",
                        help="re-add tickets the EGM printed whose issue "
                             "record this server lost, taking every amount "
                             "from the gateway's own drained records rather "
                             "than from anybody's memory")
    rp.add_argument("--client-id", default=None,
                    help="only this gateway's rows (default: every gateway)")
    rp.add_argument("--actor", default=None,
                    help="who is doing this (default: this machine's user)")
    rp.add_argument("--reason", required=True,
                    help="REQUIRED. Why these tickets are being re-added.")
    rp.add_argument("--apply", action="store_true",
                    help="actually write them. Without this it is a DRY RUN "
                         "and nothing is changed.")
    rp.add_argument("--restore", default=None, metavar="NUMBER",
                    help="restore ONE ticket the tool held back as "
                         "presented-with-unknown-outcome, because you are "
                         "holding the paper and the machine therefore did "
                         "not keep it. The amount still comes from the wire "
                         "record; the override is audited.")
    rp.add_argument("--force", action="store_true",
                    help="apply even while a gateway has not confirmed its "
                         "money rows are in. Means accepting that a ticket "
                         "redeemed at that gateway may be restored as "
                         "payable.")
    rp.set_defaults(func=cmd_reissue_printed)

    a = sub.add_parser("push-aft", help="push credits to a gateway's EGM "
                       "(AFT_TRANSFER, §8.3). The gateway refuses it unless "
                       "started with --allow-server-aft.")
    a.add_argument("client_id")
    a.add_argument("--cashable", default=None, help="currency units, e.g. 19.19")
    a.add_argument("--restricted", default=None, help="needs --pool-id")
    a.add_argument("--nonrestricted", default=None)
    a.add_argument("--pool-id", type=int, default=0,
                   help="promotional pool for restricted credits (§8.3)")
    a.add_argument("--expiration", type=int, default=0,
                   help="0 = none; otherwise MMDDYYYY or a day count (§8.3)")
    a.set_defaults(func=cmd_push_aft)

    rt = sub.add_parser("retire", help="take a gateway out of service: no "
                        "more alerts about it, key removed, records kept")
    rt.add_argument("client_id")
    rt.add_argument("--reason", required=True,
                    help="why, in a few words; shown in `status` for as "
                         "long as it stays retired")
    rt.add_argument("--force", action="store_true",
                    help="retire it although it is connected right now")
    rt.set_defaults(func=cmd_retire)

    rk = sub.add_parser("rotate-key", help="replace a connected gateway's key "
                        "by exchange; nothing is typed and the key is "
                        "never sent")
    rk.add_argument("client_id")
    rk.set_defaults(func=cmd_rotate_key)

    r = sub.add_parser("replace-pool", help="retire a gateway's pool and issue "
                       "a new one (POOL_REPLACE, §7.4)")
    r.add_argument("client_id")
    r.set_defaults(func=cmd_replace_pool)

    k = sub.add_parser("known-machines", help="the cabinets on this floor: a "
                       "gateway moving to one keeps its key")
    k.add_argument("--add", metavar="SERIAL",
                   help="put a cabinet on the list by its SAS serial number")
    k.add_argument("--remove", metavar="SERIAL", help="take one off the list")
    k.set_defaults(func=cmd_known_machines)

    x = sub.add_parser("expect-move", help="authorise ONE move of a gateway "
                       "to another cabinet, so it keeps its key")
    x.add_argument("client_id")
    x.add_argument("--minutes", type=float, default=30.0,
                   help="how long the authorisation lasts if unused "
                        "(default 30)")
    x.add_argument("--cancel", action="store_true",
                   help="withdraw an authorisation that has not been used")
    x.set_defaults(func=cmd_expect_move)

    rl = sub.add_parser("release", help="the code releases this server can "
                        "send to gateways: add, list, remove")
    rl.add_argument("action", choices=["add", "list", "remove"])
    rl.add_argument("target", nargs="?",
                    help="add: a checkout folder (or an archive, with "
                         "--version); remove: a version")
    rl.add_argument("--version", help="name for the release (default: "
                    "today's date and the start of its hash)")
    rl.set_defaults(func=cmd_release)

    rs = sub.add_parser("restart", help="restart a connected gateway's "
                        "poller, client, or both, at once")
    rs.add_argument("client_id")
    rs.add_argument("what", nargs="?", default="poller",
                    choices=["poller", "client", "both"],
                    help="default: poller")
    rs.set_defaults(func=cmd_restart)

    up = sub.add_parser("update", help="tell a gateway to install a release "
                        "this server holds")
    up.add_argument("client_id")
    up.add_argument("version")
    up.add_argument("--now", action="store_true",
                    help="install as soon as it arrives; do not wait for "
                         "zero credits")
    up.add_argument("--wait-for-zero", type=float, default=30.0,
                    metavar="MINUTES",
                    help="how long to wait for the machine to hold no "
                         "credits before giving up (default 30)")
    up.set_defaults(func=cmd_update)

    m = sub.add_parser("maintain", help="ask a gateway to prune acknowledged "
                       "rows and reclaim space now (it reports back as an "
                       "alert)")
    m.add_argument("client_id")
    m.add_argument("--no-prune", action="store_true",
                   help="reclaim free pages only; delete nothing")
    m.add_argument("--ignore-credits", action="store_true",
                   help="run even if the machine holds credits (lab use: "
                        "the default waits for zero)")
    m.add_argument("--wait-for-zero", type=float, default=0, metavar="MINUTES",
                   help="if the machine holds credits, have the gateway hold "
                        "the request this long and run it when credits reach "
                        "zero (default 0: one attempt, no waiting)")
    m.add_argument("--repeat-min-freed-mb", type=float, default=0, metavar="MB",
                   help="run again, up to ten times, until a run shrinks the "
                        "database file by less than this (default 0: one run)")
    m.set_defaults(func=cmd_maintain)

    sub.add_parser("machines", help="which cabinets each gateway has been "
                   "attached to, and how many rows came from each"
                   ).set_defaults(func=cmd_machines)
    sub.add_parser("attribute", help="give a machine to rows ingested before "
                   "the gateway reported which machine it was on"
                   ).set_defaults(func=cmd_attribute)

    st = sub.add_parser("status", help="gateways, pools, tickets, alerts")
    st.add_argument("--limit", type=int, default=10)
    st.set_defaults(func=cmd_status)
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
    if getattr(args, "system_id", 1) not in range(1, 100):
        print("--system-id must be 1-99", file=sys.stderr)
        return 2
    # ONLY `init` MAY CREATE A DATABASE.
    #
    # sqlite3.connect() makes a file that is not there, so a mistyped or
    # relative --db silently produces an EMPTY database and the command
    # then reports nonsense about it. Twice in one evening on this
    # project: a `commission` run with the template's POLLER_DB.sqlite3
    # placeholder unsubstituted, which wrote the link key beside a stray
    # file and reset the sequence counters on the wrong one; and
    # `--db cms_standin.sqlite3 push-aft 246` run from the checkout,
    # which answered "246 is not commissioned" because it was talking to
    # a database that had never heard of anything. Both read as a fault
    # in the gateway. Neither was.
    #
    # Checked HERE and not in open_db(), which is a library function that
    # legitimately opens a path for the first time.
    if args.func is not cmd_init and not os.path.exists(args.db):
        print(f"there is no database at {args.db!r}, and only `init` "
              f"creates one.\n"
              "  A relative --db resolves against the current directory, "
              "which is the usual cause: give the full path to the "
              "database the server actually runs on.\n"
              "  --db is a GLOBAL argument and goes BEFORE the subcommand.",
              file=sys.stderr)
        return 2
    try:
        return args.func(args)
    except KeyboardInterrupt:
        log("stopped")
        return 0


if __name__ == "__main__":
    sys.exit(main())
