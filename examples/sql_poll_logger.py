#!/usr/bin/env python3
"""One poll loop, one SQLite database: meters, ticket-out history,
ticket-in capture, and gateway-local cashout validation, all from a
single continuous general-poll cycle.

This is a worked, runnable example of the "local SQL layer on top of
SASClient" pattern described in MANUAL.md — a starting point for
prototyping gateway architecture, not a production drain/sync service.
Every poll failure is logged rather than raised, so one bad exchange
never stops the loop.

It is deliberately one program, not several. Only one process can safely
own the serial port's poll loop, and ticket-in/ticket-out capture both
depend on seeing the *same* continuous general-poll stream that meters
share the connection with — splitting these into separate programs would
mean two loops competing over one shared serial line, and would break
the exception-draining guarantee a real gateway depends on (an
unread exception can be overwritten by the next one if nothing drains it
fast enough — see the SAS spec's exception-queue behavior, §2.2.1).

What each cycle does, in order:

0. A validation_pool age check (see "Gateway-local cashout validation"
   below and --pool-age-alert-hours) — cheap, always run, independent of
   whether a cashout is even pending this cycle, since a stale pool is a
   condition that can otherwise go unnoticed until someone actually
   tries to spend from it.
1. A general poll, re-polled immediately (not deferred to the next
   --interval cycle) up to --general-poll-retries consecutive attempts
   on failure — see _general_poll_with_retry()'s docstring for why: SAS
   delivers one pending exception per poll, and an undrained one can be
   silently overwritten by the next, with no trail at all. If it returns
   exception 0x67 (ticket inserted), read the ticket's validation data
   (LP 70) and log it to ticket_in_events — read-only; see "What this
   does NOT do" below. If it returns 0x68 (ticket transfer complete —
   the redemption cycle finished, stacked or rejected, not which),
   read the completion status (the safe, read-only LP 71/FF status
   query) and log it to ticket_in_completions — see "What this does
   NOT do" below for how this stays read-only too. (The two are
   correlated into one row per ticket by the ticket_in_history view;
   see "Ticket-in history" below.) If it returns 0x3D
   or 0x3E (a ticket-out record is ready), drain every currently-unread
   ticket-out record (LP 4D,
   function code 0x00) into ticket_out_history. If it returns 0x57
   (system validation request — the machine is ready to print a cashout
   ticket and is waiting to be told what validation number to use),
   answer it locally from validation_pool: read the pending cashout
   amount (LP 57), take the next available number from the pool, and
   answer with it (LP 58) — see "Gateway-local cashout validation"
   below.
2. Meters — deliberately as many as this client can reach in one cycle,
   all in the same row, on the same cadence/ring-history/rollover logic
   (see the HistoryConfig docstring and MANUAL.md §4/§6): the six core
   meters (LP 0F), the eight cumulative ticket meters (LP 2F — the only
   way to reach these at all), LP 0x19/0x1C's own independent reads of
   several of the same core counters, games-since-power-up/door-closure
   (LP 0x18), total bill meters by denomination (LP 0x1E), hand-paid
   cancelled credits (LP 0x2D), current hopper status (LP 0x4F), and —
   unless --skip-full-meter-sweep is given — every other single-meter
   long poll this client knows how to read (LP 0x10-0x51/0x55, ~39
   polls). On top of that, unless --skip-table-c7-sweep is given,
   essentially the rest of Table C-7 (~154 more meter codes — every
   assigned code this client didn't already have a dedicated long poll
   for: per-denomination bill-acceptor counts, SAS-validation-specific
   meters, AFT transfer meters, and more) via LP 0x6F/0xAF in ~13
   chunked exchanges, 12 codes per exchange, self-describing size — far
   more wire-efficient per meter than the single-meter sweep, which is
   why it has its own opt-out rather than sharing
   --skip-full-meter-sweep's. Those chunks alternate between command
   codes 0x6F and 0xAF, which reach identical data: SAS implicitly ACKs
   a long poll only with a general poll or "a long poll with a different
   command byte" (Table 3.1), and a repeated identical poll is an
   implied NACK meaning "re-send what you just sent" (§3.2). 0xAF exists
   for precisely this (§7.21, and the spec's own 6.00 revision note
   "Added long poll AF as alternate 6F meter poll, to allow consecutive
   meter polls"); without alternating, a compliant machine could answer
   chunks 2..13 with chunk 1's data — wrong values in the right columns,
   with nothing raising an error.

   Two other places here issue the same command byte back-to-back, and
   SAS offers no alternate code for either: the validation-meters sweep
   (LP 0x50, 12 in a row, differing only in their data byte) and
   _drain_ticket_out_history() (LP 0x4D, function code 0x00, repeated
   until the buffer reports empty). Both are very probably fine. IGT's
   own tooling ships a meter script firing 41 consecutive LP 0x52 polls
   (sastest.ini [Meter Test]), which would be useless if machines
   re-sent the first response to every one of them; and LP 0x4D's
   "next unread, mark as read" is *designed* for repeated calls, so
   consecutive polls must advance or draining could never work at all.
   Neither is a spec guarantee, so both are worth an eye on real
   hardware — but neither is a known defect, and neither warrants
   restructuring the poll loop on inference.
   Several of these deliberately overlap: LP 0x19/0x1C, most of the
   single-meter sweep, and a good part of the Table C-7 sweep, report
   counters LP 0x0F already reports, through entirely independent
   request/response exchanges. That redundancy is the point, not an
   oversight — three long polls disagreeing about "total coin in" this
   cycle is a real finding a single poll can never surface, and a
   reference/stress-testing tool has no reason to economize on wire
   traffic the way a production gateway might. A poll failure anywhere
   in this group aborts that cycle's entire meter write, rather than
   saving a row that's fresh in some columns and stale or missing in
   others.

   "Poll failure" here means the exchange itself didn't succeed —
   SASTimeoutError, a checksum failure, anything the machine never
   coherently answered — not "the machine doesn't have this meter."
   Those are different outcomes and are handled differently. The Table
   C-7 sweep (LP 0x6F) is self-describing per meter (§7.21b): a code
   the machine doesn't implement comes back with size=0, which
   send_extended_meters() treats as a normal, present-but-absent
   result, not an error. This tool follows that: an unsupported meter
   writes NULL to just that one column and the cycle continues
   normally — it does NOT abort the write. Almost no real EGM
   implements literally all ~154 of these codes, so treating "doesn't
   have this meter" as equivalent to "communication failed" would make
   the sweep fail on essentially every real machine it's run against.

Every cycle's log line reports how long the meter poll took and across
how many exchanges (``meter_poll=X.XXXs/Nlp+Mgp``: N long polls and M
heartbeat general polls, which §2.3.3 counts against one budget) —
measured wall-clock time against whatever this ran against, not a
theoretical number. The counts are what the cycle actually sent, so a
C-7 sweep that was enabled but not due this cycle is not in them.
That's the real answer to "does this many polls fit inside
--interval on real hardware," and it comes with a WARNING if the meter
poll alone is at or above --interval, with no separate flag needed to
turn it on. --skip-full-meter-sweep is the lever if it doesn't fit.

On startup, the full ticket-out buffer (indices 1-31, non-destructive —
see send_enhanced_validation_information()'s docstring) is also read
once into ticket_out_history, so you get whatever the machine is already
holding, not just what happens from here forward.

Gateway-local cashout validation. Per the project's own Technical v3
§5.4: cashout is the one direction where the gateway IS meant to answer
without a server round-trip — the server pre-issues a batch of
validation numbers to the gateway in advance, and the gateway assigns
the next one itself when the machine asks. This is the opposite rule
from ticket-in (§5.8) below, not an inconsistency: a gateway may spend
from a pool it was already trusted with, but may never itself decide
whether someone else's ticket is genuine.

validation_pool here is a deliberately simplified stand-in for that
server-issued pool — a local SQLite table you seed (--seed-validation-
pool, or hand-insert real numbers yourself), with no protocol behind it
(no pool_epoch, no batch_uuid, no HMAC-authenticated top-up over the
network — that's real gateway<->server protocol machinery, out of scope
for a SAS wire-protocol reference client). If the pool runs out,
the cashout is left unanswered and the machine's own 10-second timeout
handles it, logged as a PoolExhausted row in poll_errors.

Separately from exhaustion, every cycle also checks how old the oldest
still-available number is (--pool-age-alert-hours, default 36 — per the
project's own Decisions Annex D-16) and raises an active, repeated
alert (a PoolStale row, plus an unmissable console line) if it's stale
— not because an old number is less valid (it isn't: age carries no
integrity meaning here, provenance is a signing concern this reference
tool doesn't implement, and consumption state is unaffected by age),
but because a pool that old almost always means either nothing is
being dispensed or nothing is topping this gateway up. This never
blocks dispensing on its own — see D-16's own reasoning for why an
age-based block would recreate, on a slower clock, exactly the
correlated-outage-time TITO disable the local pool exists to prevent.
Real order-gap detection (D-16's sharper signal, catching consumption
skipping or going non-contiguous) needs the actual server-issued
sequential/batch numbering named above as out of scope, so it isn't
attempted here either — age is the one signal available without it.

What this does NOT do BY DEFAULT: authorize or redeem tickets *coming
in*. A ticket-in event is read and logged (amount, validation data) and
`redeem_ticket()` is not called — deciding whether to pay a ticket is a
real business/security decision (see the project's own Decisions Annex),
and a reference poller has no way to make it correctly. Left unanswered,
the machine safely returns the ticket to the player after its own
30-second timeout (spec-guaranteed), so running this against a real
machine does not risk paying out incorrectly.

**--server-ticket-authority CHANGES THAT, and it is in the floor
configuration.** This paragraph said "this tool never calls
redeem_ticket()" long after it did; corrected 2026-11-16, found by
another session reading the file for the RamSys guide. Under that flag
the poller DOES answer ticket-in, in two places:

  * `_refuse_locally()` sends TICKET_UNABLE_TO_VALIDATE (0x80) when the
    gateway cannot ask — no client, no answer inside
    --ticket-query-timeout, or the backoff still running. A refusal is
    the safe direction and the customer keeps the ticket.
  * the server's verdict is sent as the transfer code it chose, with the
    amount, restricted expiration and pool id it named.

The authority is ALWAYS the server; the gateway never decides a ticket's
worth, and there is no local ticket file any more (--lab-ticket-authority
was removed 2026-11-15). But "the gateway does not decide" and "the
gateway does not act" are different claims, and only the first is true
under this flag. Without it the original paragraph still holds exactly.

ticket_in_events records that a ticket came in, with the
authority_decision column carrying what was answered;
ticket_in_completions (exception 0x68) separately records how that cycle
ended — stacked or rejected — via the safe, read-only status query
(redeem_ticket_status(), LP 71/FF).

Ticket-in history. Those two tables are the raw, append-only record of
what each exception actually reported; the ticket_in_history VIEW joins
them into one row per ticket-in cycle (what went in, what it was worth,
how it ended). It is a view and not a table on purpose: SAS gives the
host no retroactive ticket-in buffer to re-read — unlike ticket-OUT,
where LP 4D genuinely can walk the machine's own buffer by index — so
this history exists only because both halves were caught live, and
correlating them is best-effort by nature. A 0x68 can arrive with
machine_status FF and no validation data at all (nothing to join on),
and a 0x67 can be missed outright if this tool started mid-cycle or the
machine's exception buffer overflowed. A view can be redefined when
that correlation logic improves; a guess written into a column at
capture time cannot be taken back out. See the view's own comments in
SCHEMA for the matching rule and MANUAL.md §6.3.
This is a different direction from cashout validation above, not a
contradiction of it — see §5.4 vs. §5.8 in the docstring paragraph above.

What this does NOT recover: ticket-IN history before this tool started,
or before the SAS 6.02 spec's own record — because there isn't any. LP
70/71 only ever expose the *current* redemption cycle; SAS has no
ticket-in buffer the way it has one for ticket-out (LP 4D). If you need
a full ticket-in audit trail, this tool has to be running continuously
from before the first ticket you care about.

What this does NOT cover, even with the full meter sweep: per-game
meters/configuration (LP 0x52/0x53). Those are indexed by game number,
which varies per machine, so they don't fit a fixed set of columns the
way every meter above does — a real gap, not scoped out on purpose, left
for a future child table keyed on game_number.

Nothing here ever deletes a ticket-in or ticket-out row to free space,
even under sustained disk pressure — that decision belongs to whatever
eventually syncs this data to a server (see synced_at, below), matching
the project's own Technical v3 §5.9: "Prune on confirmed ACK, never on
a timer." Instead: a write that actually fails (almost always a full
partition) is reported loudly rather than silently dropped — see
_safe_commit() — and --db-size-warning-mb gives you an early signal
before that happens, not just a fault report after.

Two history modes for meters, chosen with --mode (see MANUAL.md §4 and
§6 for the full reasoning):

- ``ring`` (default): a single current-value row plus a capped,
  decoupled-cadence history ring buffer. This is the flash-safe,
  production-shaped default — a growing per-poll log is a write-wear
  problem on flash-based hardware well before it's a space problem.
- ``append``: the original unbounded, every-poll history log. Right
  for lab and stress-testing runs on normal disks, where you want every
  sample and don't care about write volume.

Whichever mode is active, a meter *decrease*, a failed poll, or an
explicit anomaly signal (see poll_and_log()'s ``anomaly`` parameter, for
callers embedding this as a library function rather than running it as
a script) makes the next few polls log at full resolution regardless of
the normal cadence — that's where the diagnostic value actually is, and
it's cheap because it's rare. A handful of fields are gauges, not
cumulative counters (current hopper level/status, current credits,
selected game number) — a decrease there is normal, not anomalous, so
they're excluded from this check; see GAUGE_METER_FIELDS.

Usage:
    python3 examples/sql_poll_logger.py gateway.ini
    python3 examples/sql_poll_logger.py gateway.ini --db gateway.sqlite3 --interval 5
    python3 examples/sql_poll_logger.py gateway.ini --cycles 100   # stop after 100 cycles
    python3 examples/sql_poll_logger.py gateway.ini --mode append  # lab/stress-testing: log every meter poll, uncapped
    python3 examples/sql_poll_logger.py gateway.ini --skip-full-meter-sweep  # skip the ~39 single-meter polls, lighter per cycle

``gateway.ini`` is the file commission_gateway.py writes (see MANUAL.md),
or one you hand-wrote in the same format.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import signal
import random
import socket
import sqlite3
import sys
import time
from dataclasses import dataclass, field

from pathlib import Path

# Run from a clone without installing: examples are the first thing anyone
# tries at a machine, and "pip install -e ." is an easy step to skip.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from saspy.config import connect_from_config, load_config
from saspy.constants import (
    AFT_TRANSFER_CODE_FULL_ONLY,
    GENERAL_POLL_EXCEPTIONS,
    HANDPAY_RESET_CODES,
    SIMPLE_METER_WIDTH_BCD,
    AftTransferType,
    ExceptionCode,
    LongPoll,
    MeterCode,
    ValidationType,
    describe_aft_transfer_status,
    clarify_exception,
    describe_exception,
    describe_redemption_status,
    TICKET_TRANSFER_CODES,
)
from saspy.exceptions import SASPreempted, SASError, SASPortCapabilityError, SASTimeoutError
from saspy.bcd import decode_bcd
from saspy.models import EnhancedValidationInfo

DEFAULT_VALIDATION_SYSTEM_ID = 1  # 0 means "deny" per Table 15.8a — never use it for a real pool entry

# --- Meter columns: every long poll this tool reads into meters_current/
#     meters_history, grouped by the poll that produces it. Defined before
#     SCHEMA so the schema's own column list is generated from these tuples
#     rather than hand-duplicated — at ~80 columns, keeping one source of
#     truth matters more than reading a literal CREATE TABLE end to end.

METER_FIELDS = (  # LP 0x0F (Table 7.1a/7.1b) — the six core meters
    "total_cancelled_credits",
    "total_coin_in",
    "total_coin_out",
    "total_drop",
    "total_jackpot",
    "games_played",
)

# Column name and MeterCode are paired by position — zip(TICKET_METER_COLUMNS,
# TICKET_METER_CODES) is the single source of truth for that mapping, used
# both to build the LP 2F request and to place its response into the row.
TICKET_METER_COLUMNS = (  # LP 0x2F — the only way to reach these at all
    "ticket_in_cashable_cents",
    "ticket_in_cashable_count",
    "ticket_in_restricted_cents",
    "ticket_in_restricted_count",
    "ticket_out_cashable_cents",
    "ticket_out_cashable_count",
    "ticket_out_restricted_cents",
    "ticket_out_restricted_count",
)
TICKET_METER_CODES = (
    MeterCode.CASHABLE_TICKET_IN_CENTS,
    MeterCode.CASHABLE_TICKET_IN_QUANTITY,
    MeterCode.RESTRICTED_TICKET_IN_CENTS,
    MeterCode.RESTRICTED_TICKET_IN_QUANTITY,
    MeterCode.CASHABLE_TICKET_OUT_CENTS,
    MeterCode.CASHABLE_TICKET_OUT_QUANTITY,
    MeterCode.RESTRICTED_TICKET_OUT_CENTS,
    MeterCode.RESTRICTED_TICKET_OUT_QUANTITY,
)  # all 8 fit in one LP 2F poll (max 10 codes per request, §7.3)

LP19_METER_COLUMNS = (  # LP 0x19 (Table 7.2b) — independent re-read of 5 of the 6 core meters
    "lp19_total_coin_in",
    "lp19_total_coin_out",
    "lp19_total_drop",
    "lp19_total_jackpot",
    "lp19_games_played",
)

LP1C_METER_COLUMNS = (  # LP 0x1C (Table 7.2c) — independent re-read of 5, plus 3 new fields
    "lp1c_total_coin_in",
    "lp1c_total_coin_out",
    "lp1c_total_drop",
    "lp1c_total_jackpot",
    "lp1c_games_played",
    "lp1c_games_won",
    "lp1c_slot_door_opened",
    "lp1c_power_reset",
)

LP18_METER_COLUMNS = (  # LP 0x18 (Table 7.7)
    "lp18_games_since_power_up",
    "lp18_games_since_door_closure",
)

# LP 0x1E — 6 "bills in" counts by DENOMINATION, in the machine's own
# configured currency. NOT US-only: the '$' in the specification's labels
# for these (and for Table C-7's 0x40-0x4F) is the spec's notation, not a
# constraint on the cabinet. Operator, 2026-11-17: "it works with
# machine's current currency settings", and the live C-7 values on the
# lab cabinet show it.
#
# THE REASON C-7 IS THE PRIMARY IS COVERAGE, NOT CURRENCY. Six fields
# here (1/5/10/20/50/100) against C-7's sixteen (adds 2, 25, 200, 250,
# 500, 1000, 2000, 2500, 5000, 10000).
#
# THE MISSING 2 IS NOT A BELIZE PROBLEM. LP 0x1E has no field for a 2,
# and the 2 is a circulating note in BOTH currencies this project will
# meet: BZD $2 and USD $2. Operator, 2026-11-17, correcting an earlier
# framing of this as BZD-specific: "USD Bill Denominations are
# 1,2,5,10,20,50,100". So a host reading only LP 0x1E under-counts the
# 2 silently, in any currency, while every other denomination looks
# right. C-7 code 0x41 carries it.
#
# MEASURED on the lab cabinet, 2026-11-17: the Bill Accounting screen
# held 32 notes / 440.00, of which LP 0x1E's six fields can see 17 /
# 410.00. The fifteen it cannot see were all 2s -- 47% of the count.
# C-7's c7_total_number_of_2_00_bills_accepted read 15 against the
# screen's 15. See HANDOVER 15b.
LP1E_METER_COLUMNS = (
    "lp1e_bills_1",
    "lp1e_bills_5",
    "lp1e_bills_10",
    "lp1e_bills_20",
    "lp1e_bills_50",
    "lp1e_bills_100",
)

LP2D_METER_COLUMNS = ("lp2d_total_hand_paid_cancelled_credits",)  # LP 0x2D, game_number=0 (all games)

LP4F_METER_COLUMNS = (  # LP 0x4F (Table 7.19a/7.19b) — gauges, not cumulative counters
    "lp4f_hopper_status",
    "lp4f_hopper_percent_full",
    "lp4f_hopper_level",
)

LP48_METER_COLUMNS = (  # LP 0x48 (Table 7.11) — snapshot of the single most-recently-accepted bill, not cumulative
    "lp48_last_bill_country_code",
    "lp48_last_bill_denomination_code",
    "lp48_last_bill_meter",
)

# 12 validation types (Table 15.13c) x 2 fields each, one LP 0x50 exchange per
# type (no batching, unlike LP 6F/2F) — see _poll_all_meters(). Column name
# derived from the ValidationType member's own name so it can't drift from
# constants.py. Explicitly redundant with MeterCode 0x80+ (Table C-7) per the
# spec's own note — deliberate, see this module's docstring on redundancy.
VALIDATION_METER_TYPES: tuple[ValidationType, ...] = tuple(ValidationType)
VALIDATION_METER_COLUMNS: dict[ValidationType, tuple[str, str]] = {
    vt: (f"lp50_{vt.name.lower()}_total_validations", f"lp50_{vt.name.lower()}_cumulative_amount_cents")
    for vt in VALIDATION_METER_TYPES
}
VALIDATION_METER_COLUMNS_FLAT: tuple[str, ...] = tuple(c for pair in VALIDATION_METER_COLUMNS.values() for c in pair)

# Every other single-meter long poll this client implements (SASClient.send_meter()),
# named "sm_" + a descriptive name so none can collide with a column above even
# where the underlying counter is the same one LP 0x0F/0x19/0x1C already report
# (e.g. sm_total_coin_in). Built from SIMPLE_METER_WIDTH_BCD so this list can
# never drift from what SASClient actually supports.
SINGLE_METER_COLUMNS: dict[LongPoll, str] = {
    LongPoll.SEND_TOTAL_CANCELLED_CREDITS_METER: "sm_total_cancelled_credits",
    LongPoll.SEND_TOTAL_COIN_IN_METER: "sm_total_coin_in",
    LongPoll.SEND_TOTAL_COIN_OUT_METER: "sm_total_coin_out",
    LongPoll.SEND_TOTAL_DROP_METER: "sm_total_drop",
    LongPoll.SEND_TOTAL_JACKPOT_METER: "sm_total_jackpot",
    LongPoll.SEND_GAMES_PLAYED_METER: "sm_games_played",
    LongPoll.SEND_GAMES_WON_METER: "sm_games_won",
    LongPoll.SEND_GAMES_LOST_METER: "sm_games_lost",
    LongPoll.SEND_CURRENT_CREDITS: "sm_current_credits",  # gauge: the player's current balance, not cumulative
    LongPoll.SEND_TOTAL_DOLLAR_VALUE_OF_BILLS: "sm_total_dollar_value_of_bills",
    LongPoll.SEND_TRUE_COIN_IN: "sm_true_coin_in",
    LongPoll.SEND_TRUE_COIN_OUT: "sm_true_coin_out",
    LongPoll.SEND_CURRENT_HOPPER_LEVEL: "sm_current_hopper_level",  # gauge
    LongPoll.SEND_BILLS_IN_METER_1: "sm_bills_in_1",
    LongPoll.SEND_BILLS_IN_METER_2: "sm_bills_in_2",
    LongPoll.SEND_BILLS_IN_METER_5: "sm_bills_in_5",
    LongPoll.SEND_BILLS_IN_METER_10: "sm_bills_in_10",
    LongPoll.SEND_BILLS_IN_METER_20: "sm_bills_in_20",
    LongPoll.SEND_BILLS_IN_METER_50: "sm_bills_in_50",
    LongPoll.SEND_BILLS_IN_METER_100: "sm_bills_in_100",
    LongPoll.SEND_BILLS_IN_METER_500: "sm_bills_in_500",
    LongPoll.SEND_BILLS_IN_METER_1000: "sm_bills_in_1000",
    LongPoll.SEND_BILLS_IN_METER_200: "sm_bills_in_200",
    LongPoll.SEND_BILLS_IN_METER_25: "sm_bills_in_25",
    LongPoll.SEND_BILLS_IN_METER_2000: "sm_bills_in_2000",
    LongPoll.SEND_BILLS_IN_METER_2500: "sm_bills_in_2500",
    LongPoll.SEND_BILLS_IN_METER_5000: "sm_bills_in_5000",
    LongPoll.SEND_BILLS_IN_METER_10000: "sm_bills_in_10000",
    LongPoll.SEND_BILLS_IN_METER_20000: "sm_bills_in_20000",
    LongPoll.SEND_BILLS_IN_METER_25000: "sm_bills_in_25000",
    LongPoll.SEND_BILLS_IN_METER_50000: "sm_bills_in_50000",
    LongPoll.SEND_BILLS_IN_METER_100000: "sm_bills_in_100000",
    LongPoll.SEND_BILLS_IN_METER_250: "sm_bills_in_250",
    LongPoll.SEND_CREDIT_AMOUNT_OF_ALL_BILLS_ACCEPTED: "sm_credit_amount_of_all_bills_accepted",
    LongPoll.SEND_COIN_AMOUNT_FROM_EXTERNAL_ACCEPTOR: "sm_coin_amount_from_external_acceptor",
    LongPoll.SEND_BILLS_IN_STACKER_COUNT: "sm_bills_in_stacker_count",
    LongPoll.SEND_BILLS_IN_STACKER_CREDIT_AMOUNT: "sm_bills_in_stacker_credit_amount",
    LongPoll.SEND_TOTAL_GAMES_IMPLEMENTED: "sm_total_games_implemented",  # config, not really a meter, kept for completeness
    LongPoll.SEND_SELECTED_GAME_NUMBER: "sm_selected_game_number",  # gauge: current game, not cumulative
}
assert set(SINGLE_METER_COLUMNS) == set(SIMPLE_METER_WIDTH_BCD), (
    "SINGLE_METER_COLUMNS must cover exactly what SASClient.send_meter() supports"
)

# Every Table C-7 meter code NOT already covered by TICKET_METER_COLUMNS above
# — roughly the rest of the table (~154 codes: core/extended/bill-denomination,
# SAS-validation-specific, AFT-specific; see MeterCode's own docstring for the
# exact ranges). Read via LP 0x6F (send_extended_meters()), 12 codes per
# exchange (self-describing size, unlike LP 2F) — see _poll_all_meters().
# Column name is "c7_" + the MeterCode member's own name, lowercased, so
# every one of these is traceable back to its exact spec entry with no
# separate name-mapping table to keep in sync (unlike SINGLE_METER_COLUMNS
# above, which is hand-mapped because LongPoll names don't read as column
# names directly). Built from MeterCode directly so this can never drift
# from what the enum actually contains.
TABLE_C7_EXTENDED_CODES: tuple[MeterCode, ...] = tuple(c for c in MeterCode if c not in TICKET_METER_CODES)
TABLE_C7_EXTENDED_COLUMNS: tuple[str, ...] = tuple(f"c7_{c.name.lower()}" for c in TABLE_C7_EXTENDED_CODES)
TABLE_C7_CHUNK_SIZE = 12  # LP 0x6F's own per-request limit (§7.21)
TABLE_C7_CHUNK_COUNT = -(-len(TABLE_C7_EXTENDED_CODES) // TABLE_C7_CHUNK_SIZE)  # ceil division

# Gauges: fields that go up AND down in normal operation, so a decrease here
# is not the diagnostic signal it is for a cumulative counter. Excluded from
# poll_and_log()'s burst-arming "decreased" check, not from the row itself.
GAUGE_METER_FIELDS = frozenset(
    {
        "lp4f_hopper_status",
        "lp4f_hopper_percent_full",
        "lp4f_hopper_level",  # also the one field here that can be None (Table 7.19a: no hopper-level sensor)
        "sm_current_credits",
        "sm_current_hopper_level",
        "sm_selected_game_number",
        "c7_current_credits",  # MeterCode.CURRENT_CREDITS (0x0C) — same gauge as sm_current_credits, different long poll
        "c7_current_restricted_credits",  # MeterCode.CURRENT_RESTRICTED_CREDITS (0x1B)
        "c7_number_of_bills_currently_in_stacker",  # fills/empties with normal operation, not cumulative
        "c7_total_value_of_bills_currently_in_stacker_credits",
        "c7_weighted_average_theoretical_payback_percentage",  # a percentage, not a counter
        "lp48_last_bill_country_code",  # identifies whichever bill was *last* accepted, not a running total
        "lp48_last_bill_denomination_code",
        "lp48_last_bill_meter",  # cumulative for that one denomination, but which denomination is "last" changes cycle to cycle
    }
)

# Column *order* only -- every one of these already exists in one of the
# group tuples above; this doesn't add a new poll or change what's read,
# just where it lands in the row. Front-loads the meters the business
# actually watches day to day, ahead of the long tail of redundant/
# secondary reads (LP 19/1C re-reads, the single-meter sweep, Table C-7,
# per-validation-type meters, etc.), which keep their existing relative
# order after it. "Ticket in"/"ticket out"/"promo ticket in"/"promo
# ticket out" are the cashable/restricted LP 2F pairs -- SAS calls
# restricted tickets "promotional" throughout (see ValidationType) --
# each kept as its natural (cents, count) pair, cents first, matching
# how TICKET_METER_COLUMNS itself already orders them.
PRIORITY_METER_COLUMNS = (
    "total_coin_in",
    "total_coin_out",
    "total_cancelled_credits",
    "total_jackpot",
    "sm_total_dollar_value_of_bills",
    "games_played",
    "ticket_in_cashable_cents",
    "ticket_in_cashable_count",
    "ticket_out_cashable_cents",
    "ticket_out_cashable_count",
    "ticket_in_restricted_cents",
    "ticket_in_restricted_count",
    "ticket_out_restricted_cents",
    "ticket_out_restricted_count",
)

_ALL_GROUPED_METER_COLUMNS = (
    METER_FIELDS
    + TICKET_METER_COLUMNS
    + LP19_METER_COLUMNS
    + LP1C_METER_COLUMNS
    + LP18_METER_COLUMNS
    + LP1E_METER_COLUMNS
    + LP2D_METER_COLUMNS
    + LP4F_METER_COLUMNS
    + LP48_METER_COLUMNS
    + tuple(SINGLE_METER_COLUMNS.values())
    + TABLE_C7_EXTENDED_COLUMNS
    + VALIDATION_METER_COLUMNS_FLAT
)
assert set(PRIORITY_METER_COLUMNS) <= set(_ALL_GROUPED_METER_COLUMNS), (
    "PRIORITY_METER_COLUMNS can only reorder columns that already exist above"
)
ALL_METER_FIELDS = PRIORITY_METER_COLUMNS + tuple(
    f for f in _ALL_GROUPED_METER_COLUMNS if f not in PRIORITY_METER_COLUMNS
)
# A third category, and the EGM proving it on 2026-10-28 is why it exists.
# These are not cumulative counters and not free-moving gauges: they count
# up from zero and are RESET BY A SPECIFIC EVENT. "Games since last power
# reset" going 13 -> 0 is not an anomaly, it is the power cycle. The lab
# cabinet lost power mid-soak, these dropped, and the run logged "meter
# decrease detected" for something that had behaved exactly as specified.
#
# The consequence outside this file is worse than a spurious burst. The
# rollover correction in the Linux migration spec §8.2 prepends an unbounded
# generation digit on a confirmed drop, so applying it here would turn a
# legitimate reset of 13 -> 0 into 100,000,000 -- permanently, since the
# corrected value is defined to be monotonic forever. Any host doing
# missing-digit correction has to exclude these by name.
#
# Note what is NOT here: lp1c_slot_door_opened and lp1c_power_reset are, per
# Table 7.2c, the "slot door opened meter" and "power reset meter" -- counts
# of how many times each has happened, which only ever rise.
RESET_ON_EVENT_METER_FIELDS = frozenset(
    {
        "lp18_games_since_power_up",        # Table 7.7
        "lp18_games_since_door_closure",    # Table 7.7
        "c7_games_since_last_power_reset",  # MeterCode 0x25
        "c7_games_since_slot_door_closure",  # MeterCode 0x26
    }
)

DECREASE_CHECK_FIELDS = tuple(
    f for f in ALL_METER_FIELDS
    if f not in GAUGE_METER_FIELDS and f not in RESET_ON_EVENT_METER_FIELDS)

# The ONLY meters that both Table C-7 and the single-meter long polls can
# read. Nine overlap; c7_current_credits is a gauge and moves between the
# two polls of one sweep, so eight are comparable.
#
# Operator, 2026-11-28: "What I actually want is a full meter sweep when a
# gateway is connected to a new machine, only after verifying that C7
# table is matching the full meters, then we can use C7. And if c7 never
# works, then we use the fallback on that particular egm."
#
# WHAT AGREEMENT PROVES, AND WHAT IT DOES NOT. These eight span codes 0x00
# to 0x24 and four-byte BCD, so a framing or offset fault in the C-7
# reader shows up here. They CANNOT prove the other 146 decode correctly:
# nothing else on the wire can read those, which is the whole reason the
# fallback list exists.
C7_VERIFY_PAIRS: tuple[tuple[str, str], ...] = (
    ("c7_total_coin_in_credits", "sm_total_coin_in"),
    ("c7_total_coin_out_credits", "sm_total_coin_out"),
    ("c7_total_jackpot_credits", "sm_total_jackpot"),
    ("c7_total_cancelled_credits", "sm_total_cancelled_credits"),
    ("c7_games_played", "sm_games_played"),
    ("c7_games_won", "sm_games_won"),
    ("c7_games_lost", "sm_games_lost"),
    ("c7_total_drop_credits", "sm_total_drop"),
)
# A RAM-CLEARED CABINET READS ZERO ON ALL EIGHT, and zero equals zero.
# Accepting that would "verify" C-7 on exactly the event that triggers the
# check -- a new epoch is usually a RAM clear -- and prove nothing at all.
# So a verdict needs this many pairs that AGREE and are NON-ZERO; until
# then the answer is "not yet", not "yes".
C7_VERIFY_MIN_NONZERO = 2
# AND A DISAGREEMENT HAS TO PERSIST. The C-7 chunk and the single-meter
# poll for the same meter happen at different moments of one sweep, so a
# game completing between them moves games_won by one and coin_in by a
# bet -- legitimately, on any machine being played. A decode fault does
# not come and go: it disagrees every cycle. Same shape as
# C7_EMPTY_SWEEPS_BEFORE_GIVING_UP, and for the same reason.
C7_VERIFY_DISAGREEMENTS_BEFORE_DISTRUST = 3


# THE TWO PATHS TO ONE METER DO NOT HAVE TO BE THE SAME WIDTH, and when
# they are not, comparing them raw condemns a healthy cabinet.
#
# A single-meter long poll answers in a FIXED number of BCD bytes (§7.2):
# four for every cumulative meter this client reads. LP 0x6F declares a
# size PER METER (§7.21b), so a cabinet may keep the same counter wider
# and report the whole of it. Once that meter has turned over, the two
# answers differ by a whole multiple of the narrow meter's range -- from
# the first sweep, for the rest of the cabinet's life, with nothing wrong
# anywhere. A floor machine turns a four-byte meter over roughly monthly,
# so a machine already in service is past its first turn before this
# gateway is ever connected to it.
#
# Operator, 2026-12-04: *"Roll overs will be handled at the server only
# ... Gateway will be acknowledged that there's a rollover but no
# calculation will be reflected to the gateway."* That rules both halves
# of what follows. Reducing two readings to a width the cabinet ITSELF
# declared is not a calculation about money: nothing is added, no figure
# is invented, and both sides are cut to the same size before being asked
# whether they agree. Deciding the width when the cabinet has NOT declared
# it would be reasoning rather than observing, so that case is held
# instead -- and said out loud, which is the "acknowledged" half.
SINGLE_METER_DIGITS: dict[str, int] = {
    column: 2 * SIMPLE_METER_WIDTH_BCD[poll]
    for poll, column in SINGLE_METER_COLUMNS.items()
    if poll in SIMPLE_METER_WIDTH_BCD
}
C7_CODE_BY_COLUMN: dict[str, int] = {
    f"c7_{code.name.lower()}": int(code) for code in TABLE_C7_EXTENDED_CODES
}


# THE VALIDATION METERS ARE THE ONES THAT MUST MATCH.
#
# Operator, 2026-11-29: "most important are validation meters.. they all
# have to match the c7 table."
#
# Read the twelve LP 0x50 validation types (Table 15.13c) and the reason
# is plain: EVERY ONE OF THEM IS A TICKET OR A HANDPAY. Cashable and
# restricted tickets in and out, tickets printed from an AFT transfer,
# and the four handpay categories -- cancelled credit and jackpot, each
# with and without a printed receipt. Unwanted handpays and wrong player
# data are why this project exists. This is that entire surface, and
# Table C-7 carries the same meters at codes 0x80-0x93 and 0xA8-0xAB, in
# cents AND in quantity.
#
# Pairing on the COUNT as well as the amount is most of the value. A
# decode fault that shifts a byte can leave an amount that still looks
# like money; it cannot leave a plausible count beside it.
#
# THESE PAIRS BLOCK A VERDICT. Each is a validation type and the C-7 code
# of the same name, which leaves nothing to interpret.
def _c7_validation_pairs(*specs) -> tuple[tuple[str, str], ...]:
    """(validation type name, C-7 stem[, quantity column]) -> cents and
    count pairs.

    The LP 0x50 side is derived from the ValidationType member's own name
    and the C-7 side from the MeterCode's, so neither can drift from
    constants.py -- the same reason VALIDATION_METER_COLUMNS is derived
    rather than written out.

    SAS'S OWN NAMING IS NOT SYMMETRIC, so a stem does not always carry.
    0xAA is IN_HOUSE_RESTRICTED_TRANSFERS_TO_TICKET_CENTS but its count
    is 0xAB, IN_HOUSE_TRANSFERS_TO_TICKET_THAT_INCLUDED_RESTRICTED_
    AMOUNTS_QUANTITY -- a different sentence, not a suffix. The third
    element names that column outright.

    AND EVERY COLUMN IS ASSERTED TO EXIST. A pair naming a column the
    sweep does not write is not an inert mistake: both sides read None
    forever, the pair is never comparable, and under "all of them have to
    match" it would block every verdict on this cabinet silently. The
    first version of this function produced exactly one such pair. It
    failed at import instead of at 3am.
    """
    pairs = []
    for spec in specs:
        vt_name, c7_stem = spec[0], spec[1]
        qty_col = spec[2] if len(spec) > 2 else f"c7_{c7_stem}_quantity"
        vt = ValidationType[vt_name]
        total_col, amount_col = VALIDATION_METER_COLUMNS[vt]
        for lp50_col, c7_col in ((amount_col, f"c7_{c7_stem}_cents"),
                                 (total_col, qty_col)):
            if c7_col not in TABLE_C7_EXTENDED_COLUMNS:
                raise AssertionError(
                    f"{vt_name}: {c7_col} is not swept by Table C-7; a pair "
                    "naming it could never be compared")
            if lp50_col not in VALIDATION_METER_COLUMNS_FLAT:
                raise AssertionError(f"{vt_name}: {lp50_col} is not an LP "
                                     "0x50 column")
            pairs.append((lp50_col, c7_col))
    return tuple(pairs)


C7_VALIDATION_PAIRS: tuple[tuple[str, str], ...] = _c7_validation_pairs(
    # a ticket REDEEMED is a ticket IN -- the three redemption types
    ("CASHABLE_TICKET_REDEEMED", "regular_cashable_ticket_in"),
    ("RESTRICTED_PROMOTIONAL_TICKET_REDEEMED", "validation_restricted_ticket_in"),
    ("NONRESTRICTED_PROMOTIONAL_TICKET_REDEEMED", "nonrestricted_ticket_in"),
    # a ticket FROM CASHOUT is a ticket OUT
    ("RESTRICTED_PROMOTIONAL_TICKET_FROM_CASHOUT", "validation_restricted_ticket_out"),
    # and the four handpay categories, named identically on both sides
    ("CANCELLED_CREDIT_HANDPAY_RECEIPT_PRINTED",
     "validated_cancelled_credit_handpay_receipt_printed"),
    ("JACKPOT_HANDPAY_RECEIPT_PRINTED",
     "validated_jackpot_handpay_receipt_printed"),
    ("CANCELLED_CREDIT_HANDPAY_NO_RECEIPT",
     "validated_cancelled_credit_handpay_no_receipt"),
    ("JACKPOT_HANDPAY_NO_RECEIPT",
     "validated_jackpot_handpay_no_receipt"),
    # PROMOTED FROM THE UNPROVEN TIER 2026-11-29, on asset 246's own
    # numbers rather than on a reading of Table 15.13c:
    #
    #   LP 0x2F ticket_out_cashable_cents        14,075,135
    #   Table C-7 regular_cashable_ticket_out    14,075,135
    #   LP 0x50 type 0x00 cumulative amount      14,075,135
    #
    # Three independent long polls, exact, on fourteen million cents.
    #
    # The doubt was the type's own name: "cashable ticket OR HANDPAY WIN
    # (no lockup)" could make it a superset. Working it through, a
    # no-lockup handpay win that goes through VALIDATION is validated
    # because something was printed, and what is printed is a cashable
    # ticket -- so the two coincide by construction, not just on this
    # cabinet. The one case that would separate them is a no-lockup
    # handpay win validated WITHOUT a cashable ticket, and if this pair
    # ever disagrees persistently that is the first thing to look for:
    # a finding about the cabinet, not a fault in the pairing.
    ("CASHABLE_TICKET_OR_HANDPAY_WIN_NO_LOCKUP",
     "regular_cashable_ticket_out"),
)

# AND FOUR PAIRINGS I WILL NOT GUESS AT, because a wrong pairing
# manufactures exactly the false disagreement the quiet-cycle gate exists
# to prevent -- and would condemn a healthy cabinet on my reading of a
# table rather than on its own data. They are compared and REPORTED,
# never blocking, until asset 246's own numbers settle them:
#
#   CASHABLE_TICKET_OR_HANDPAY_WIN_NO_LOCKUP -- the name says it may also
#     count handpay wins paid without a lockup, which would make it a
#     SUPERSET of regular cashable ticket out rather than a twin.
#   the three *_FROM_AFT_TRANSFER types -- a ticket printed from an AFT
#     transfer plausibly advances BOTH the ticket-out meter and the
#     transfers-to-ticket meter, so 0x50 type 0x02 may equal 0xA8, or
#     0x86, or the sum, or neither.
#
# deploy/validation_crosscheck.sql prints all three sources side by side
# from meters_history. When the numbers say which, these move up.
# A NEW CABINET IS LOCKED OUT OF PLAY UNTIL THE C-7 QUESTION IS ANSWERED.
#
# Operator, 2026-11-29: "what i am planning to add is to remotely disable
# the gaming machine until c7 is verified... once we know if we'll use c7
# fallback or c7 table is okay, gaming machine will be enabled for
# gaming."
#
# THE GATE IS A DECIDED QUESTION, NOT A POSITIVE ANSWER, and that
# distinction is the whole safety of it. "Until C-7 is verified" would
# leave a cabinet that simply does not implement LP 0x6F disabled
# forever. Any of these three is an answer:
#
#     c7_supported is False   no C-7 at all      -> fallback
#     c7_verified   is True   C-7 agrees         -> C-7
#     c7_verified   is False  C-7 answers wrong  -> fallback
#
# AND IT HELPS RATHER THAN FIGHTS. The verdict needs a cycle on which
# nothing moved, and a machine locked out of play is a machine where
# nothing moves -- so the lockout is what produces the quiet cycle it is
# waiting for.
#
# SCOPED TO A NEW EPOCH, NOT TO EVERY INTERROGATION. The gateway
# interrogates on every comms-restored gap, and §14m is a cable swap no
# detector saw; disabling the floor on every comms blip would be its own
# incident. A new epoch is a new cabinet, a RAM clear or a machine
# change -- commissioning, which is when this is wanted, and a handful of
# events a month rather than an hour.
#
# §7.4.1 ON WHAT A DISABLED MACHINE CAN STILL DO: an idle machine
# disables immediately "except for cash-out and change/attendant", and an
# active one first finishes the current game cycle. **A player's credits
# are not trapped.** That is the single most important property here and
# it comes from the spec, not from hoping.
# 120, NOT 90, at the operator's instruction on 2026-11-29: "just to be
# at the safe side, please set the lockuot timeout to 120 seconds
# (providing that as soon as c7 confirmed, lockup will be lifted without
# waiting the timeout)". It is: measured at 1.4 MILLISECONDS between
# VERIFIED and LP 0x02 once the release moved onto the deciding cycle.
#
# THIS BOUNDS THE WAIT FOR AN ANSWER, NOT THE TOTAL LOCKOUT -- the
# operator's own choice of clock, so that the interrogation does not eat
# the budget. The worst case a customer sees is therefore interrogation
# plus this: about 47s + 120s on asset 246. Measured verdict waits so
# far are 18.8s, 38.1s and 59.2s, so the margin is real rather than
# nominal; 86.3s on 2026-11-29 at 10:23 came within 3.7s of the old 90
# when the bound still covered the whole lockout, which is what prompted
# both the change of clock and this headroom.
# WHAT HAS TO MOVE BEFORE A PROVISIONAL VERDICT CAN BE SETTLED.
#
# Operator, 2026-11-29: "it should stay provisional status until game is
# played and the first cashout after coin in and coin out meters moved.
# we may schedule a c7 verification right after the first cashout after
# games played, games won, games lost, coin in and coin out meters
# moved."
#
# THE PROBLEM IT SOLVES. A new gateway on a freshly RAM-cleared cabinet
# reads ZERO on all eight pairs and all sixty money meters.
# C7_VERIFY_MIN_NONZERO needs two non-zero agreeing meters, so no verdict
# is reachable -- the lockout times out with no answer, the LP 0x2F
# fallback runs, and the cabinet stays unverified until a human walks
# over and does bill in, ticket out, ticket in. On a hundred new
# cabinets that is a hundred visits before any of them trusts C-7.
#
# WHAT A WALL OF ZEROS IS AND IS NOT. It is not evidence that C-7 is
# correct. It IS evidence of no decode fault: a cabinet shifting bytes
# answers with garbage, not with clean zeros across seventy-six meters
# that each agree with their own second source. So the cabinet is used,
# marked PROVISIONAL, nothing is stored, and every pair stays
# outstanding.
#
# AND A PROVISIONAL PAIR CLEARS ONLY ON A NON-ZERO AGREEMENT, which is
# the whole mechanism. Without that rule the confirmation pass would
# clear all eight on the first sweep -- zero equals zero -- and a
# cabinet would promote itself to a full verdict having proved nothing.
#
# THE CASHOUT IS THE TRIGGER, and the operator's choice of it is better
# than waiting for the 593s sweep to coincide with a quiet cycle: a
# cashout is simultaneously money that has completed a full path AND a
# cabinet that has just gone quiet. Once these five have moved, the full
# sweep runs every cycle so the first quiet one settles the question.
C7_PROVISIONAL_WATCH: tuple[str, ...] = (
    "games_played", "total_coin_in", "total_coin_out",
    "sm_games_won", "sm_games_lost",
)


def provisional_meters_moved(state: "PollState", values: dict) -> bool:
    """Has anything the operator named moved since the provisional verdict?"""
    base = state.c7_provisional_baseline or {}
    for column in C7_PROVISIONAL_WATCH:
        was, now_ = base.get(column), values.get(column)
        if was is not None and now_ is not None and int(now_) > int(was):
            return True
    return False


C7_VERDICT_DISABLE_TIMEOUT_S = 120.0


ATTENDANT_OUT_OF_SERVICE_EXCEPTION = 0x86

# HOW MANY CONSECUTIVE CYCLES A SUPPORTED LONG POLL MAY BE REFUSED, WHILE
# GENERAL POLLS KEEP ANSWERING, BEFORE IT STOPS BEING READ AS A LINK FAULT.
#
# Three, for the same reason the RTE escalation uses three: one is noise,
# two is a coincidence, and the thing this must not break -- a cable pull
# the general poll's retry budget absorbed -- resolves inside one or two
# cycles either way. A lockup lasts as long as it takes somebody to walk
# to the machine.
REFUSED_POLL_STREAK_BEFORE_NOT_A_LINK_FAULT = 3


def note_refused_poll(state, poll_name: str, known_good: bool) -> bool:
    """Is this a cabinet REFUSING a poll rather than a link going down?

    True once a supported long poll has timed out on
    REFUSED_POLL_STREAK_BEFORE_NOT_A_LINK_FAULT consecutive cycles while
    the GENERAL POLL kept answering. A link that carries general polls is
    up, whatever one long poll does on it.

    Extracted from the cycle so it can be tested without driving one: the
    bug it fixes produced three log lines every four seconds for as long
    as a cabinet sat in a handpay lockup, and a test that needs a whole
    poll loop to reproduce that is a test nobody writes.
    """
    if not known_good:
        return False
    if state.general_poll_ok_this_cycle:
        state.refused_poll_streak[poll_name] = (
            state.refused_poll_streak.get(poll_name, 0) + 1)
    else:
        # The general poll is failing too, so this IS the link. Reset, and
        # let the gap clock do its job -- which is what this whole branch
        # was written for on 2026-11-17.
        state.refused_poll_streak.pop(poll_name, None)
        state.refused_poll_reported.discard(poll_name)
    return (state.refused_poll_streak.get(poll_name, 0)
            >= REFUSED_POLL_STREAK_BEFORE_NOT_A_LINK_FAULT)


def clear_refused_poll(state, poll_name: str) -> None:
    """The poll answered again: forget the streak, and allow the next
    episode to be reported. Silence on recovery is deliberate -- a
    cabinet coming out of a lockup is not news."""
    state.refused_poll_streak.pop(poll_name, None)
    state.refused_poll_reported.discard(poll_name)
    # Re-arm the multi-byte link fault once enough polls are answering again
    # that the condition no longer holds. Checked rather than assumed: one
    # poll recovering out of four does not mean the link carries frames.
    if not multibyte_link_looks_down(state):
        state.multibyte_link_reported = False


# HOW MANY DISTINCT KNOWN-GOOD LONG POLLS MUST BE FAILING AT ONCE BEFORE
# "THE CABINET IS REFUSING ONE POLL" BECOMES "THE LINK CANNOT CARRY
# MULTI-BYTE FRAMES".
#
# Two, and the reason is a measurement rather than a feeling. A cabinet in
# a handpay or jackpot lockup -- the case note_refused_poll() above was
# written for -- declines the polls that lockup gates, which in practice is
# one family at a time. A link that has lost the ability to carry multi-byte
# frames declines EVERY long poll, because none of them fit, while general
# polls keep answering perfectly: a single byte sent straight after our own
# transmission always lands.
#
# MEASURED 2026-11-30, and this is the fault that made the constant
# necessary. An unbonded bench gave:
#
#     A. plain general poll        30/30
#     B. sync byte, every gap      30/30
#     C. 0x54 / 0x1F / 0x0F / 0xA0  0/10 each
#
# while the poller logged 709 consecutive meter-poll failures AND NEVER
# DECLARED THE LINK DOWN -- because note_refused_poll() returned True for
# each poll separately and said, correctly for one poll and wrongly for all
# of them, "the link is up; this cabinet is declining one long poll". Eight
# hours went into the wire on the strength of that sentence.
#
# The premise it rests on -- "a link that carries general polls is up" -- is
# false, and wire_diagnostics.py's own docstring has said so all along: "a
# bus that passes A and B can still fail every long poll."
DISTINCT_POLLS_REFUSED_BEFORE_LINK_FAULT = 2


def multibyte_link_looks_down(state) -> bool:
    """Is this the LINK failing on multi-byte frames rather than a cabinet
    refusing one poll?

    True once DISTINCT_POLLS_REFUSED_BEFORE_LINK_FAULT different known-good
    long polls are each in a full refusal streak at the same time. One poll
    refused is a cabinet state; all of them refused, with general polls
    still answering, is a link that carries single bytes and nothing longer.

    Deliberately reads the same streak counters note_refused_poll() keeps,
    so there is no second notion of "refused" to drift out of step with the
    first.
    """
    return sum(
        1 for count in state.refused_poll_streak.values()
        if count >= REFUSED_POLL_STREAK_BEFORE_NOT_A_LINK_FAULT
    ) >= DISTINCT_POLLS_REFUSED_BEFORE_LINK_FAULT


def _verdict_key(state) -> tuple[str, str, str] | None:
    """(serial, asset, sas_version), or None if identity is unread.

    ASSET as well as serial: the operator's rule since 2026-11-18 is
    that no asset number is used twice on a floor, so a serial under a
    different asset is a cabinet that has been MOVED -- a swap by any
    useful definition, whatever the serial says.

    SAS_VERSION as well as both: a RAM clear keeps the verdict, and a
    clear is usually a technician inside the machine. The same visit can
    bring new firmware, and new firmware is new meter-reporting code --
    the only thing the verification actually measures. A reflash that
    changes the reported version therefore earns a fresh verdict, while
    a pure clear does not.

    All three required. A verdict must never be restored onto a cabinet
    we have not fully identified.
    """
    identity = getattr(state, "identity", None) or {}
    serial = identity.get("serial_number")
    asset = identity.get("asset_number")
    version = identity.get("sas_version")
    if not serial or not asset or not version:
        return None
    return (str(serial), str(asset), str(version))


def remember_c7_verdict(conn, state, now: str, detail: str) -> None:
    """Record a POSITIVE verdict so the next connection can skip it."""
    key = _verdict_key(state)
    if conn is None:
        return
    if key is None:
        # LOUD, because the alternative is re-verifying for ever with no
        # reason given. _verdict_key() needs serial, asset AND
        # sas_version; any one missing means the identity poll did not
        # answer in full, and a verdict that cannot be filed under a
        # cabinet is a verdict earned again on every connection.
        #
        # LAB-PENDING 22's lesson applied before it bites: the previous
        # silent failure in this file cost a round of "why didn't it
        # give already verified?" and the answer was invisible.
        identity = getattr(state, "identity", None) or {}
        missing = [f for f in ("serial_number", "asset_number",
                               "sas_version") if not identity.get(f)]
        # HELD, NOT THROWN AWAY -- and the old wording was false.
        #
        # MEASURED 2026-11-30, and it is the ORDINARY case on a floor
        # install, not an edge one:
        #
        #   23:10:34  interrogation 24 (first_connect): 0 games, 5.2s
        #             -- the poller started before the SAS cable was
        #             connected, so identity stayed empty
        #   23:27:48  cable arrives -> comms_restored -> new epoch
        #   23:28:28  verdict earned, CANNOT BE KEYED, discarded
        #   23:28:29  the interrogation reads identity in full
        #
        # One second later the key existed. The verdict was discarded
        # anyway, so the cabinet paid 38.7s of lockout and would pay it
        # again on every reconnection for ever.
        #
        # And the message sent the operator to the cabinet for nothing:
        # "the cabinet's identity is incomplete" is not what happened.
        # The identity poll had not been ASKED yet this run. A cabinet
        # that genuinely will not answer it is a different fault with a
        # different response, and only interrogate() can tell them apart.
        state.c7_verdict_unstored = (now, detail)
        msg = ("Table C-7 verified, but the verdict cannot be filed YET: "
               f"the identity poll has not answered in full this run "
               f"({', '.join(missing)} not read). HOLDING the verdict; it "
               "is filed the moment the identity poll answers, which the "
               "interrogation does next. If this cabinet truly will not "
               "give its identity, the interrogation says so separately "
               "and THEN the verdict is earned again on every connection.")
        print(f"[{now}] {msg}", file=sys.stderr)
        _record_poll_error(conn, now, "c7_verdict", "VerdictHeldForIdentity",
                           msg)
        return
    try:
        conn.execute(
            "INSERT INTO c7_verdicts (serial_number, asset_number, "
            "sas_version, verified_at, epoch_id, detail) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(serial_number, asset_number, sas_version) "
            "DO UPDATE SET verified_at = excluded.verified_at, "
            "epoch_id = excluded.epoch_id, detail = excluded.detail",
            (key[0], key[1], key[2], now, state.epoch_id, detail))
        _safe_commit(conn, now)
    except sqlite3.Error as exc:
        # NOT SILENT. A swallowed error here is exactly how the
        # sas_version schema change vanished for an hour on 2026-11-29:
        # the INSERT named a column the live table did not have and
        # nobody heard it. See LAB-PENDING 22.
        print(f"[{now}] Table C-7 verified, but the verdict COULD NOT BE "
              f"STORED ({type(exc).__name__}: {exc}). This cabinet will "
              "be re-verified on every connection.", file=sys.stderr)


def flush_c7_verdict(conn, state, now: str) -> bool:
    """File a verdict that was earned before the identity poll answered.

    The bridge for the ordering remember_c7_verdict() documents: on a
    comms-restored cycle the C-7 verdict is reached BEFORE the
    interrogation that reads serial, asset and SAS version, so the key
    does not exist yet. Called right after identity is read, which is the
    first moment it can succeed.

    Returns whether anything was filed, so the caller can say so. Silent
    when nothing is held, because the ordinary case is nothing held.
    """
    held = getattr(state, "c7_verdict_unstored", None)
    if not held:
        return False
    if _verdict_key(state) is None:
        # The identity poll answered, but not in full. Keep holding: a
        # later attempt may complete it (the re-read runs up to 5 times),
        # and discarding here would be the bug this function exists for.
        return False
    earned_at, detail = held
    state.c7_verdict_unstored = None
    remember_c7_verdict(conn, state, now,
                        f"{detail} (verdict earned at {earned_at}, filed "
                        "once the identity poll answered)")
    print(f"[{now}] the Table C-7 verdict earned at {earned_at} is now "
          "FILED against this cabinet's identity: the next connection "
          "restores it instead of locking the machine out to earn it "
          "again.")
    return True


def forget_c7_verdict(conn, identity: dict, now: str) -> None:
    """Throw away a stored verdict this cabinet has disproved.

    Called ONLY from the three paths where C-7 was caught being wrong:
    a revocation after the verdict, a distrust before one, and C-7 going
    silent on money LP 0x50 reports. Not from a RAM clear -- see the
    c7_verdicts schema comment -- and not from a machine swap, which
    needs no call because the new cabinet has a different key and
    simply finds no row.
    """
    identity = identity or {}
    serial = identity.get("serial_number")
    asset = identity.get("asset_number")
    version = identity.get("sas_version")
    if conn is None or not serial or not asset or not version:
        return
    try:
        conn.execute("DELETE FROM c7_verdicts WHERE serial_number = ? "
                     "AND asset_number = ? AND sas_version = ?",
                     (str(serial), str(asset), str(version)))
        _safe_commit(conn, now)
    except sqlite3.Error:
        pass


def restore_c7_verdict(conn, state, now: str) -> bool:
    """Put back a verdict this cabinet already earned. True if restored.

    Restores the FULL verdict, pairs included: a stored row is only ever
    written once every blocking pair agreed, so there is nothing left
    outstanding. The outstanding machinery stays live for a verdict
    reached in THIS run.
    """
    key = _verdict_key(state)
    if conn is None or key is None:
        return False
    try:
        row = conn.execute(
            "SELECT verified_at, detail FROM c7_verdicts WHERE "
            "serial_number = ? AND asset_number = ? AND sas_version = ?",
            key).fetchone()
    except sqlite3.Error:
        return False
    if not row:
        return False

    # THE ROW IS THE AUTHORITY, AND IT IS CHECKED FIRST. A RAM clear
    # deletes it, so a cabinet that cleared finds nothing here and falls
    # through to the reset -- which is why this cannot short-circuit on
    # "we already hold a verdict" before the lookup.
    already = state.c7_verified is True
    state.c7_verified = True
    state.c7_disagreements = 0
    state.c7_disagreeing = ()
    state.c7_pairs_outstanding = ()
    state.c7_verified_epoch = state.epoch_id
    if already:
        # SILENT. We are re-stamping a verdict this process already
        # holds, not restoring one.
        #
        # The operator saw "ALREADY VERIFIED ... Not re-verifying" print
        # 2.6 SECONDS AFTER the VERIFIED line it refers to, which reads
        # as the gateway contradicting itself. The cause is an ordering
        # quirk older than this feature: the epoch check sits at the top
        # of the cycle and maintain_epoch() decides the epoch near the
        # bottom, so the cycle that opens an epoch stamps
        # c7_verified_epoch with the PREVIOUS value and the next cycle
        # reads a change that did not happen. Harmless until something
        # announced it.
        return True
    print(f"[{now}] Table C-7 was ALREADY VERIFIED on this cabinet "
          f"(serial {key[0]}, asset {key[1]}) at {row[0]}, and the "
          "interrogation says it is the same machine with no RAM clear. "
          "Not re-verifying. Using C-7.")
    return True


def seed_meter_baseline(client, state, now: str) -> bool:
    """One LP 0x0F before the lockout: prove the link, and leave a
    baseline behind. Returns whether the cabinet answered.

    TWO JOBS, AND BOTH ARE THE OPERATOR'S.

    1. "One thing we have to be sure before sending the lockup signal is
       to make sure that sas communication is successful" (2026-11-29).
       send_shutdown() already raises on a dead link, but a cabinet that
       is still booting is the case he actually hit: after the power
       outage at 12:14 the lockout appears to have been sent to a machine
       that was not awake, and nothing stopped it. A long poll that
       ANSWERED is the only proof the link is real, so one is taken first
       and the lockout is skipped if it does not.

    2. It removes 38 seconds from every lockout. The first poll cycle
       after a restart has no `last_meters`, so machine_moved_this_cycle()
       returns True -- "unknown counts as moved", which is right and stays
       right -- and that cycle is STRUCTURALLY INCAPABLE of reaching a
       verdict. On asset 246 at 19:12 it was the 38.3s interrogation
       sweep: thirty-eight seconds of a cabinet locked out of play while
       the gateway proved it had nothing to compare against. With a
       baseline in hand the first cycle can decide.

    Six meters, not a full sweep: LP 0x0F is one exchange and carries
    exactly METER_FIELDS, which is the dense half of C7_MOVEMENT_WATCH --
    the columns every cycle reads and the ones the gate actually relies
    on. A partial last_meters is safe by construction: every consumer
    reads it with .get() and treats absent as unknown.
    """
    try:
        meters = client.send_meters_10_through_15()
    except SASError as exc:
        print(f"[{now}] no meter baseline: {type(exc).__name__}: {exc}. "
              "The cabinet has not answered a long poll yet.",
              file=sys.stderr)
        return False
    state.last_meters = {f: getattr(meters, f, None) for f in METER_FIELDS}
    return True


def _persist_lockout(conn, now: str, held: bool, reason: str = "") -> None:
    """Record, durably, whether this gateway is holding a play lockout."""
    if conn is None:
        return
    try:
        conn.execute(
            "INSERT INTO play_lockout (id, locked_at, pid, reason, epoch_id) "
            "VALUES (1, ?, ?, ?, "
            "(SELECT id FROM machine_epochs WHERE ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1)) ON CONFLICT(id) DO UPDATE SET "
            "locked_at = excluded.locked_at, pid = excluded.pid, "
            "reason = excluded.reason, epoch_id = excluded.epoch_id",
            (now if held else None, os.getpid(), reason or None))
        _safe_commit(conn, now)
    except sqlite3.Error:
        pass


def release_orphaned_lockout(client, conn, now: str) -> bool:
    """Give play back if a PREVIOUS run died holding a lockout.

    This is what makes it safe to lock a cabinet out BEFORE the
    interrogation -- the operator's "bound the time spent waiting for an
    answer, not the total". Interrogation is ~150 long polls and can take
    46s on a played cabinet; if the process dies in there, the in-process
    in-process timer never fires and the teardown never runs. The row does.

    Called before anything else touches the machine, so a cabinet left
    disabled by a killed predecessor is playable again within one startup
    rather than until somebody notices.
    """
    # THE POLL IS SENT WHETHER OR NOT A ROW SAYS TO (2026-12-10).
    #
    # OPERATOR: *"sending an unlock poll, doesn't hurt even if the machine
    # wasn't locked"*. That is his, from the floor, and it is what turns
    # this from a conditional repair into an unconditional precaution --
    # the premise the asterisked order of §49 rests on, confirmed rather
    # than derived.
    #
    # WHAT IT COVERS THAT THE ROW CANNOT. Writing the claim before LP 0x01
    # closed the signal window, but three ways to end up disabled with no
    # row survived it, and all three ended here at a `return False` with
    # the poll unsent:
    #
    #   * `_persist_lockout()` swallows `sqlite3.Error`, so a full disk or
    #     a lock held past the timeout means the claim was never written;
    #   * the row cannot be READ (same causes, the other direction), and
    #     "I cannot tell" was being treated as "nothing is held";
    #   * no database at all on this call.
    #
    # A cabinet disabled by any of those was unplayable until a person
    # noticed. One long poll at start-up is the whole price of ruling it
    # out, and §7.4's LP 0x02 on a machine that is already enabled is a
    # no-op.
    #
    # AND IT CANNOT UNDO A DECISION THAT IS NOT OURS. His ruling of
    # 2026-12-09, measured: LP 0x02 does NOT clear an attendant's
    # out-of-service (reserved) state, and that survives a power cycle. So
    # a precautionary unlock cannot put a machine somebody deliberately
    # reserved back on the floor. The C-7 gate's own arming happens AFTER
    # this call, so it cannot undo that either.
    locked_at, pid, readable = None, None, False
    if conn is not None:
        try:
            row = conn.execute("SELECT locked_at, pid FROM play_lockout "
                               "WHERE id = 1").fetchone()
            readable = True
        except sqlite3.Error:
            row = None
        if row and row[0]:
            locked_at, pid = row[0], row[1]

    if not locked_at:
        # NOTHING RECORDED, so this is a precaution and not an event: it
        # is sent, and it is not announced. A line here would print on
        # every ordinary start of every gateway and teach a reader to skip
        # the ones that matter.
        try:
            client.send_startup()
        except SASError as exc:
            # Only worth a word where the row could not be READ, because
            # then this was the one chance to rule out a disabled cabinet
            # and it has been missed. A readable-and-empty row means
            # nothing was held, and a bad link reports itself everywhere
            # else within the second.
            if conn is not None and not readable:
                detail = (
                    f"could not read play_lockout AND could not send the "
                    f"precautionary LP 0x02: {type(exc).__name__}: {exc}. "
                    "If a previous run died holding a lockout, this "
                    "cabinet is still unplayable and nothing else will "
                    "clear it. Check with 'python3 examples/play_lockout.py "
                    "<gateway.ini> --enable'.")
                print(f"[{now}] {detail}", file=sys.stderr)
                try:
                    _record_poll_error(conn, now, "c7_play_lockout",
                                       "OrphanedLockout", detail)
                except sqlite3.Error:
                    pass
        return False
    try:
        client.send_startup()
    except SASError as exc:
        detail = (f"A PREVIOUS RUN (pid {pid}) LEFT THIS CABINET LOCKED OUT "
                  f"at {locked_at} and the start-up failed: "
                  f"{type(exc).__name__}: {exc}. THE CABINET IS PROBABLY "
                  "STILL UNPLAYABLE. Clear it with 'python3 "
                  "examples/play_lockout.py <gateway.ini> --enable'.")
        print(f"[{now}] {detail}", file=sys.stderr)
        _record_poll_error(conn, now, "c7_play_lockout", "OrphanedLockout",
                           detail)
        return False
    _persist_lockout(conn, now, False)
    # "died at {locked_at}" WAS A LIE, AND IT COST THE OPERATOR TIME
    # DURING A LIVE INCIDENT. locked_at is when the LOCKOUT WAS PLACED.
    # Nothing records when the run died -- it was killed -- so he read
    # "died at 22:07:02", which was the same instant as the LOCKED OUT
    # line above it, and reasonably concluded the run died the moment it
    # locked the cabinet out. It had in fact run for another sixty
    # seconds and been SIGABRTed by the watchdog.
    #
    # Seventh of the timestamp family, and the only one that stated a
    # fact it did not have rather than one it measured at the wrong
    # moment. Say what the row knows.
    # AND "locked this cabinet out" IS NOW A CLAIM, NOT A FACT -- so it is
    # no longer stated as one. Since 2026-12-10 the row is written BEFORE
    # LP 0x01 goes out, to close a window where a signal between the two
    # left a disabled cabinet with nothing to release it. The price is
    # that a row can now exist for a lockout that was never sent, if the
    # process died inside that same instant.
    #
    # THE EIGHTH OF THE TIMESTAMP FAMILY WOULD HAVE BEEN THIS LINE. The
    # note above records that "died at {locked_at}" was a lie that cost
    # him time in a live incident, and the rule drawn from it was "say
    # what the row knows". The row knows a lockout was INTENDED; whether
    # the cabinet heard it is exactly what is not recorded.
    detail = (f"A previous run (pid {pid}) recorded a play lockout at "
              f"{locked_at} and did not live to release it (when it died "
              "is not recorded; `systemctl status` and the journal have "
              "it). PLAY GIVEN BACK (LP 0x02) before doing anything "
              "else. The row is written before LP 0x01 is sent, so on "
              "rare occasions the cabinet may never have been disabled "
              "at all -- the LP 0x02 is a precaution either way and an "
              "enabled machine ignores it. The in-process bound cannot "
              "survive a SIGKILL or a watchdog abort; this row can, "
              "which is what makes it safe to lock the cabinet out "
              "before the interrogation.")
    print(f"[{now}] {detail}")
    _record_poll_error(conn, now, "c7_play_lockout", "OrphanedLockoutCleared",
                       detail)
    return True


def arm_c7_play_lockout(client, conn, state, now: str, mono_now: float,
                        timeout_s: float = C7_VERDICT_DISABLE_TIMEOUT_S) -> None:
    """Lock the cabinet out of play for the duration of the C-7 question.

    Called once per epoch, and only when the question is actually open:
    a cabinet whose verdict survived the epoch change needs no lockout.
    """
    # EXCEPTION 0x86 IS NOT CONSULTED HERE, AND THAT IS THE OPERATOR'S
    # RULING, 2026-12-05: "0x86 shouldn't prevent LP 0x01 being sent.
    # 0x86 is a totally different and unrelated path."
    #
    # It used to be. This function returned without sending anything
    # while an attendant had the cabinet out of service -- added
    # 2026-11-29 under the reading that LP 0x02 might clear their
    # lockout, so the safe move looked like touching nothing. That
    # reading was measured false (LAB-PENDING 18), and the skip outlived
    # it by a week.
    #
    # WHAT THE SKIP COST, which is why it is gone rather than merely
    # unnecessary. The gate arms ONCE PER EPOCH and only while the C-7
    # question is open. A cabinet out of service at that moment got no
    # lockout and no second chance -- so when the attendant put it back
    # in service with the question still open, it played with its money
    # meters unverified for the rest of that epoch. The C-7 gate exists
    # to prevent exactly that, and the skip was a hole straight through
    # it. HANDOVER SS24d names the same mechanism as the danger of a
    # FALSE 0x86 from the address-6 NACK collision.
    #
    # "The lockout buys nothing on a quiet cabinet" was the other
    # argument for it, and it is true and beside the point: the lockout
    # is not only about quiet, it is the claim that keeps the machine
    # unplayable until the verdict lands.
    # THE CLAIM IS WRITTEN BEFORE THE LOCKOUT IS SENT (2026-12-10).
    #
    # It used to be written after, and between the two was a window: a
    # SIGTERM there -- `_stop` raises KeyboardInterrupt, so it can land
    # between any two statements -- left the cabinet DISABLED with no row,
    # and `release_orphaned_lockout()` keys off that row. Nothing would
    # have released it on the next start, or the one after.
    #
    # Operator, 2026-12-09: "It is unlikely to have an orphaned lockout,
    # but it is good to be prepared for every possible scenario."
    #
    # THE TWO FAILURES ARE NOT THE SAME SIZE, which is the whole argument
    # for this order. A row with no lockout costs one LP 0x02 on the next
    # start, which a cabinet that is already enabled ignores. A lockout
    # with no row costs a gaming machine nobody can play and nobody is
    # looking for. So the row goes first and is TAKEN BACK if the send
    # fails.
    _persist_lockout(conn, now, True, "table c-7 verdict pending")
    try:
        client.send_shutdown()
    except SASError as exc:
        # A LOCKOUT THAT FAILED IS NOT A REASON TO STOP POLLING. The
        # meters are still read, the verdict is still reached, and the
        # fallback still covers the money. Record it and carry on.
        #
        # And the claim comes back: the machine was never disabled, so a
        # row saying it was would send the next start chasing a lockout
        # that never existed.
        _persist_lockout(conn, now, False)
        detail = (f"could not lock the cabinet out of play for the Table "
                  f"C-7 verdict: {type(exc).__name__}: {exc}. Polling "
                  "continues and the verdict will still be reached; the "
                  "machine was simply never disabled.")
        print(f"[{now}] {detail}", file=sys.stderr)
        _record_poll_error(conn, now, "c7_play_lockout", type(exc).__name__,
                           detail)
        return
    state.gaming_disabled_at = mono_now
    state.gaming_disabled_epoch = state.epoch_id
    print(f"[{now}] Cabinet LOCKED OUT OF PLAY (LP 0x01) until the Table "
          f"C-7 question is answered, at most {timeout_s:.0f}s. §7.4.1: "
          "cash-out and change/attendant still work, and an active "
          "machine finishes its current game first. The lockout is also "
          "what produces the quiet cycle the verdict needs.")


def release_c7_play_lockout(client, conn, state, now: str, mono_now: float,
                            timeout_s: float = C7_VERDICT_DISABLE_TIMEOUT_S
                            ) -> None:
    """Give play back: on a verdict, or on the timeout, whichever first.

    THE TIMEOUT IS THE POINT, not a fallback. A machine left disabled
    because a gateway died, hung or lost its cable is far worse than a
    machine running on the LP 0x2F fallback with C-7 unverified -- every
    meter is still read either way, so giving up is MILD and refusing to
    give up is a dead cabinet on the floor that nobody can explain.
    """
    if state.gaming_disabled_at is None:
        return

    # THE CLOCK STARTS WHEN A VERDICT BECOMES POSSIBLE, NOT WHEN THE
    # LOCKOUT WAS PLACED. Operator, 2026-11-29: "Start the clock at the
    # verdict attempt, not at the lockout -- bound the time spent waiting
    # for an answer, not the total. 90s keeps meaning what you meant by
    # it."
    #
    # The lockout is now placed BEFORE the interrogation, which took 46.2s
    # on asset 246 and is the window a player could otherwise spend on a
    # cabinet whose C-7 nobody has checked. Counting that against the
    # bound would mean 46.2 + 61.4 = 107.6s and the timeout firing with
    # the question still open -- play given back WITHOUT an answer, the
    # exact opposite of the intent.
    #
    # So the first cycle that could reach a verdict starts the clock. The
    # 90s is what a customer waits for an ANSWER; interrogation time is
    # not that, and is reported separately.
    if state.c7_verdict_clock_from is None:
        state.c7_verdict_clock_from = mono_now
    locked_for = mono_now - state.gaming_disabled_at
    waited = mono_now - state.c7_verdict_clock_from
    decided = not c7_question_open(state)
    timed_out = waited >= timeout_s

    # WHOSE DISABLE IS IT, AND CAN OURS BE CLEARED WITHOUT CLEARING
    # THEIRS? MEASURED AND SETTLED BY THE OPERATOR, 2026-12-05. He put
    # the question on 2026-11-29 -- "I guess, out of service by attendant
    # is different than sas host disabled status. Am I mistaken?" -- and
    # then answered it from the cabinet: "Yes definitely ... LP 0x02
    # doesn't clear the attendant's lockout state (reserved). Reserve
    # also survives a machine reboot."
    #
    # TWO INDEPENDENT CONDITIONS, then. LP 0x01/0x02 set and clear the
    # HOST disable and nothing else; the attendant's out-of-service is
    # the machine's own state, outlives a power cycle, and our start-up
    # does not touch it. A cabinet is playable only if neither holds.
    # send_startup()'s "or any other means" means other HOST-side means.
    #
    # SO THERE IS NOTHING TO HOLD, and the hold this function used to
    # carry is gone. It existed only against the other reading -- that
    # LP 0x02 clears whatever is holding the cabinet out, which would
    # have put a machine somebody deliberately locked out back on the
    # floor. That reading is now measured wrong. Dropping the hold also
    # removes the window it created, in which this gateway's own disable
    # outlived its own verdict by up to the 90s bound for a reason that
    # does not exist.
    #
    # THE ATTENDANT'S STATE IS STILL REPORTED, ONCE. A human having taken
    # this cabinet out of service is worth knowing when reading the log,
    # and it explains a cabinet that stays unplayable after our LP 0x02.
    # It is no longer a gate.
    if state.attendant_out_of_service and not state.attendant_state_reported:
        state.attendant_state_reported = True
        print(f"[{now}] NOTE: an attendant has this cabinet out of "
              "service (exception 0x86). That is a SEPARATE condition "
              "from this gateway's lockout: our LP 0x02 clears OUR "
              "disable only and leaves theirs standing, and theirs "
              "survives a reboot. Measured by the operator 2026-12-05.")

    if not decided and not timed_out:
        return

    try:
        client.send_startup()
    except SASError as exc:
        detail = (f"COULD NOT GIVE PLAY BACK after {waited:.0f}s: "
                  f"{type(exc).__name__}: {exc}. THE CABINET MAY STILL BE "
                  "LOCKED OUT. Retried every cycle from here; if it does "
                  "not clear, an attendant can re-enable the machine at "
                  "the cabinet.")
        print(f"[{now}] {detail}", file=sys.stderr)
        _record_poll_error(conn, now, "c7_play_lockout", type(exc).__name__,
                           detail)
        return  # keep gaming_disabled_at set, so the next cycle retries

    state.gaming_disabled_at = None
    state.gaming_disabled_epoch = None
    state.c7_verdict_clock_from = None
    _persist_lockout(conn, now, False)
    if decided:
        print(f"[{now}] Play GIVEN BACK (LP 0x02) after {locked_for:.1f}s "
              f"locked out ({waited:.1f}s of it waiting for a verdict): "
              f"{c7_verdict_source(state)}.")
    else:
        detail = (f"PLAY GIVEN BACK ON THE {timeout_s:.0f}s TIMEOUT after "
                  f"{locked_for:.1f}s locked out, with the Table C-7 "
                  "question still open."
                  + (" THE ATTENDANT STILL HAS THIS CABINET OUT OF SERVICE "
                     "(0x86): this LP 0x02 clears THIS GATEWAY'S disable "
                     "only and the cabinet stays out of service on the "
                     "attendant's own, which the operator measured on "
                     "2026-12-05. This start-up released nothing of "
                     "theirs."
                     if state.attendant_out_of_service else "") + " The cabinet is "
                  "playable and the LP 0x2F fallback is supplying the "
                  "money meters, so no meter is unread -- but this "
                  "cabinet reached no verdict in the window and that is "
                  "worth looking at: it means no cycle was both quiet and "
                  "carried the sweeps it needed.")
        print(f"[{now}] {detail}", file=sys.stderr)
        _record_poll_error(conn, now, "c7_play_lockout", "C7VerdictTimeout",
                           detail)


def c7_question_open(state: "PollState") -> bool:
    """Is the C-7 source still undecided on this cabinet?"""
    if state.c7_supported is False:
        return False
    return state.c7_verified is None


def c7_verdict_source(state: "PollState") -> str:
    """What the answer turned out to be, for the log line."""
    if state.c7_supported is False:
        return "no Table C-7 on this cabinet; the LP 0x2F fallback is the source"
    if state.c7_verified is False:
        return ("Table C-7 answers but disagrees; the LP 0x2F fallback is "
                "the source")
    return "Table C-7 verified; it is the source"


C7_VALIDATION_PAIRS_OBSERVED: tuple[tuple[str, str], ...] = _c7_validation_pairs(
    # Three left, all AFT-to-ticket, and THIS GATEWAY CANNOT PRODUCE
    # THEM. §8.3 lets a transfer target a printed ticket instead of the
    # credit meter; aft_push_credits.py sends exactly one transfer type,
    # IN_HOUSE_TO_GAMING_MACHINE (0x00), and IN_HOUSE_TO_TICKET (0x20)
    # and DEBIT_TO_TICKET (0x60) are never sent.
    #
    # Operator, 2026-11-29: "we don't do aft ticket printing.. For now
    # AFT is there only to push credits on the machine."
    #
    # So these read zero for the life of the cabinet. They are not
    # unfinished work -- zero equals zero, they agree trivially and
    # block nothing, and the pairing stays unproven only because the
    # transaction that would prove it does not exist here. If a floor
    # ever starts printing tickets from transfers, run
    # deploy/validation_crosscheck.py afterwards and the real numbers
    # will say which C-7 code each type lands on. Until then there is
    # nothing to measure and nothing to wait for.
    ("CASHABLE_TICKET_FROM_AFT_TRANSFER", "in_house_cashable_transfers_to_ticket"),
    ("RESTRICTED_TICKET_FROM_AFT_TRANSFER",
     "in_house_restricted_transfers_to_ticket",
     "c7_in_house_transfers_to_ticket_that_included_restricted_amounts_quantity"),
    ("DEBIT_TICKET_FROM_AFT_TRANSFER", "debit_ticket_out"),
)


# Money meters that Table C-7 is the ONLY source for. Audited
# 2026-11-28 against SINGLE_METER_COLUMNS, TICKET_METER_CODES and
# VALIDATION_METER_COLUMNS: these 60 appear in none of them.
#
# THE INTERLOCK ABOVE SAYS a cabinet without LP 0x6F 'still has most
# of those meters behind the 39 single polls'. MOST, not all --
# and the ones it does not have are the money. Operator,
# 2026-11-28: "We won't ignore any money moving meter especially
# if they exist on c7 table."
#
# Read through LP 0x2F, ten at a time, ONLY when decide_c7_support()
# has ruled the cabinet out -- never as a second source alongside a
# working C-7 sweep (operator: "fallback only. Only if EGM doesn't
# provide c7 table"). They land in the SAME c7_* columns, so every
# report and query is indifferent to which transport fetched them.
C7_FALLBACK_METER_CODES: tuple[MeterCode, ...] = (
    MeterCode.TOTAL_HAND_PAID_CANCELLED_CREDITS,
    MeterCode.TOTAL_CREDITS_FROM_COIN_ACCEPTOR,
    MeterCode.TOTAL_CREDITS_PAID_FROM_HOPPER,
    MeterCode.TOTAL_CREDITS_FROM_COINS_TO_DROP,
    MeterCode.TOTAL_CREDITS_FROM_BILLS_ACCEPTED,
    MeterCode.TOTAL_TICKET_IN_CREDITS,
    MeterCode.TOTAL_TICKET_OUT_CREDITS,
    MeterCode.TOTAL_ELECTRONIC_TRANSFERS_TO_GAMING_MACHINE_CREDITS,
    MeterCode.TOTAL_ELECTRONIC_TRANSFERS_TO_HOST_CREDITS,
    MeterCode.TOTAL_RESTRICTED_AMOUNT_PLAYED_CREDITS,
    MeterCode.TOTAL_NONRESTRICTED_AMOUNT_PLAYED_CREDITS,
    MeterCode.CURRENT_RESTRICTED_CREDITS,
    MeterCode.TOTAL_MACHINE_PAID_PAYTABLE_WIN_CREDITS,
    MeterCode.TOTAL_MACHINE_PAID_PROGRESSIVE_WIN_CREDITS,
    MeterCode.TOTAL_MACHINE_PAID_EXTERNAL_BONUS_WIN_CREDITS,
    MeterCode.TOTAL_ATTENDANT_PAID_PAYTABLE_WIN_CREDITS,
    MeterCode.TOTAL_ATTENDANT_PAID_PROGRESSIVE_WIN_CREDITS,
    MeterCode.TOTAL_ATTENDANT_PAID_EXTERNAL_BONUS_WIN_CREDITS,
    MeterCode.TOTAL_WON_CREDITS,
    MeterCode.TOTAL_HAND_PAID_CREDITS,
    MeterCode.TOTAL_CREDITS_FROM_EXTERNAL_COIN_ACCEPTOR,
    MeterCode.TOTAL_CASHABLE_TICKET_IN_CREDITS,
    MeterCode.TOTAL_REGULAR_CASHABLE_TICKET_IN_CREDITS,
    MeterCode.TOTAL_RESTRICTED_PROMOTIONAL_TICKET_IN_CREDITS,
    MeterCode.TOTAL_NONRESTRICTED_PROMOTIONAL_TICKET_IN_CREDITS,
    MeterCode.TOTAL_CASHABLE_TICKET_OUT_CREDITS,
    MeterCode.TOTAL_RESTRICTED_PROMOTIONAL_TICKET_OUT_CREDITS,
    MeterCode.ELECTRONIC_REGULAR_CASHABLE_TRANSFERS_TO_GAMING_MACHINE_CREDITS,
    MeterCode.ELECTRONIC_RESTRICTED_PROMOTIONAL_TRANSFERS_TO_GAMING_MACHINE_CREDITS,
    MeterCode.ELECTRONIC_NONRESTRICTED_PROMOTIONAL_TRANSFERS_TO_GAMING_MACHINE_CREDITS,
    MeterCode.ELECTRONIC_DEBIT_TRANSFERS_TO_GAMING_MACHINE_CREDITS,
    MeterCode.ELECTRONIC_REGULAR_CASHABLE_TRANSFERS_TO_HOST_CREDITS,
    MeterCode.ELECTRONIC_RESTRICTED_PROMOTIONAL_TRANSFERS_TO_HOST_CREDITS,
    MeterCode.ELECTRONIC_NONRESTRICTED_PROMOTIONAL_TRANSFERS_TO_HOST_CREDITS,
    MeterCode.TOTAL_VALUE_OF_BILLS_CURRENTLY_IN_STACKER_CREDITS,
    MeterCode.TOTAL_CREDITS_FROM_BILLS_TO_DROP,
    MeterCode.TOTAL_CREDITS_FROM_BILLS_DIVERTED_TO_HOPPER,
    MeterCode.TOTAL_CREDITS_FROM_BILLS_DISPENSED_FROM_HOPPER,
    MeterCode.REGULAR_CASHABLE_TICKET_IN_CENTS,
    MeterCode.VALIDATION_RESTRICTED_TICKET_IN_CENTS,
    MeterCode.NONRESTRICTED_TICKET_IN_CENTS,
    MeterCode.REGULAR_CASHABLE_TICKET_OUT_CENTS,
    MeterCode.VALIDATION_RESTRICTED_TICKET_OUT_CENTS,
    MeterCode.DEBIT_TICKET_OUT_CENTS,
    MeterCode.VALIDATED_CANCELLED_CREDIT_HANDPAY_RECEIPT_PRINTED_CENTS,
    MeterCode.VALIDATED_JACKPOT_HANDPAY_RECEIPT_PRINTED_CENTS,
    MeterCode.VALIDATED_CANCELLED_CREDIT_HANDPAY_NO_RECEIPT_CENTS,
    MeterCode.VALIDATED_JACKPOT_HANDPAY_NO_RECEIPT_CENTS,
    MeterCode.IN_HOUSE_CASHABLE_TRANSFERS_TO_GAMING_MACHINE_CENTS,
    MeterCode.IN_HOUSE_RESTRICTED_TRANSFERS_TO_GAMING_MACHINE_CENTS,
    MeterCode.IN_HOUSE_NONRESTRICTED_TRANSFERS_TO_GAMING_MACHINE_CENTS,
    MeterCode.DEBIT_TRANSFERS_TO_GAMING_MACHINE_CENTS,
    MeterCode.IN_HOUSE_CASHABLE_TRANSFERS_TO_TICKET_CENTS,
    MeterCode.IN_HOUSE_RESTRICTED_TRANSFERS_TO_TICKET_CENTS,
    MeterCode.DEBIT_TRANSFERS_TO_TICKET_CENTS,
    MeterCode.BONUS_CASHABLE_TRANSFERS_TO_GAMING_MACHINE_CENTS,
    MeterCode.BONUS_NONRESTRICTED_TRANSFERS_TO_GAMING_MACHINE_CENTS,
    MeterCode.IN_HOUSE_CASHABLE_TRANSFERS_TO_HOST_CENTS,
    MeterCode.IN_HOUSE_RESTRICTED_TRANSFERS_TO_HOST_CENTS,
    MeterCode.IN_HOUSE_NONRESTRICTED_TRANSFERS_TO_HOST_CENTS,
)
C7_FALLBACK_COLUMNS: tuple[str, ...] = tuple(
    f"c7_{m.name.lower()}" for m in C7_FALLBACK_METER_CODES)
# LP 0x2F carries no per-meter size byte (§7.3), so ten is the cap.
C7_FALLBACK_CHUNK_SIZE = 10
C7_FALLBACK_CHUNK_COUNT = -(-len(C7_FALLBACK_METER_CODES)
                            // C7_FALLBACK_CHUNK_SIZE)

# EVERY COLUMN THE VERIFICATION COMPARES, DERIVED -- NEVER HAND-PICKED.
#
# machine_moved_this_cycle() shipped watching six counters: games played,
# coin in and coin out, on both sides. The comparison it guards reads
# SEVENTY-SIX -- the sixteen in C7_VERIFY_PAIRS and the sixty the fallback
# checks against itself -- so sixty-eight of them could move between the
# two reads with the gate calling the cycle quiet. Each one that does is a
# false disagreement, and three of those distrust a healthy C-7:
#
#   * a free game pays from the JACKPOT meter and takes nothing from coin
#     in -- the operator hit exactly this on 2026-11-29;
#   * a bill pushed in between the C-7 chunk and the 0x2F poll for the
#     same meter moves DROP and BILLS ACCEPTED while no game is running;
#   * an AFT landing mid-sweep moves
#     c7_total_electronic_transfers_to_gaming_machine_credits, one of the
#     sixty, so the gateway's own transfer could condemn the cabinet.
#
# The watch list is therefore the comparison list itself. Adding a pair to
# C7_VERIFY_PAIRS can never again leave a hole in the gate, which is the
# whole point of deriving it. Watching a BALANCE (current credits,
# current restricted) rather than a counter is correct here: it only has
# to answer "did anything compared move", not "did it go up".
# AND THE DENSE WITNESSES, which the first derived version still missed.
#
# Every column above is SPARSE: the sm_* side is read every 593s, the c7_*
# side only on a cycle that swept C-7, and the sixty only on a cycle that
# ran the fallback. On 2026-11-29 00:09:46 the gateway was draining -- 8
# long polls, no C-7 sweep -- so every watched column was absent, "absent
# is not movement" (correctly) found nothing, and the next cycle compared
# a cabinet that was plainly being played. It reported
# c7_total_restricted_amount_played_credits 60 LOWER and
# c7_current_restricted_credits 60 HIGHER in 0x6F than in 0x2F: one
# 60-credit restricted bet, landing between the two reads, reported as
# the cabinet disagreeing with itself.
#
# METER_FIELDS is LP 0x0F, one of the eight grouped polls every cycle
# makes regardless of cadence or drain, and it carries the same six
# quantities as five of the eight pairs. It is the witness that is always
# there. LP 0x19 and 0x1C re-read five of the six independently, so they
# cover a cycle where 0x0F timed out -- and it does time out: 61 times in
# one hour on 2026-11-28.
C7_MOVEMENT_WATCH: frozenset[str] = frozenset(
    [column for pair in C7_VERIFY_PAIRS for column in pair]
    + list(C7_FALLBACK_COLUMNS)
    + list(METER_FIELDS) + list(LP19_METER_COLUMNS)
    + list(LP1C_METER_COLUMNS)
    # and both sides of every validation pair: a ticket redeemed or a
    # handpay taken between the two reads moves these and nothing else.
    + [c for pair in C7_VALIDATION_PAIRS for c in pair]
    + [c for pair in C7_VALIDATION_PAIRS_OBSERVED for c in pair])


# The 8 long-poll exchanges _poll_all_meters() always makes, regardless of
# --skip-full-meter-sweep/--skip-table-c7-sweep: send_meters_10_through_15,
# send_selected_meters (ticket meters), send_meters_11_through_15,
# send_extended_meters_group, send_games_since_power_up_and_door_closure,
# send_total_bill_meters, send_total_hand_paid_cancelled_credits,
# send_current_hopper_status. Used only to report how many exchanges a
# cycle's meter_poll timing covered.
GROUPED_METER_POLL_COUNT = 8

_METER_COLUMN_DDL = ",\n    ".join(f"{field} INTEGER" for field in ALL_METER_FIELDS)

# KEEP IN STEP WITH gateway/db.py's LINK_SCHEMA, which defines pool_fills
# too because either process may reach a fresh database first, and
# examples/ does not import gateway/. A test asserts they match.
POOL_FILLS_DDL = """CREATE TABLE IF NOT EXISTS pool_fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filled_at TEXT NOT NULL,
    source TEXT NOT NULL,              -- 'server-batch' | 'pool_replace' | 'poller-seed'
    issued INTEGER NOT NULL,           -- numbers this fill added
    revoked INTEGER NOT NULL DEFAULT 0,-- numbers it revoked, if a replacement
    available_after INTEGER NOT NULL,  -- THE POOL SIZE, counted after the fill
    pool_epoch INTEGER,
    batch_uuid TEXT,
    synced_at TEXT,
    epoch_id INTEGER           -- which cabinet; see handpay_queue's note
);"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS meters_current (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    polled_at TEXT NOT NULL,
    epoch_id INTEGER,
    {_METER_COLUMN_DDL},
    -- Drained like every other table. ON BOTH METER TABLES, and the second
    -- one is not redundant: latest_c7_meters is
    --   SELECT * FROM meters_current UNION ALL SELECT * FROM meters_history
    -- so the two must keep identical column lists or the view pairs the
    -- wrong columns. Requested by the server side on 2026-11-16 for exactly
    -- that reason.
    --
    -- meters_current is NEVER drained even so: it is one row rewritten in
    -- place, so a single drain would leave the server holding a reading that
    -- is stale for ever. The column exists here to keep the view honest.
    -- gateway/db.py refuses the table by name.
    synced_at TEXT
);

CREATE TABLE IF NOT EXISTS meters_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    polled_at TEXT NOT NULL,
    epoch_id INTEGER,
    {_METER_COLUMN_DDL},
    -- The table this column is actually for. Until it existed, meter
    -- history was the one thing the gateway collected that the server never
    -- received -- so a server restored from backup had no way to get it
    -- back, which is the hole in the disaster-recovery argument the
    -- retention spec rests on.
    synced_at TEXT
);

CREATE TABLE IF NOT EXISTS meter_capacities (
    -- WHAT THE MACHINE SAYS EACH METER'S CAPACITY IS, which is the only
    -- statement of it anybody gets. Built 2026-12-03 on his instruction,
    -- after the other agent found they could not correct a rollover
    -- per-meter without it.
    --
    -- §7.21: a meter rolling over at 99,999,999 "would therefore always
    -- have a size byte of 04 ... A meter with a maximum capacity of 12
    -- digits would always have a size byte of 06". So the modulus is
    -- 10 ** digits, PER METER, and never a constant 100,000,000 -- which
    -- is his own "remember not all meters are same length".
    --
    -- LP 0x2F has no size byte at all (fixed widths from Table C-7), so
    -- LP 0x6F is the only place this is visible and the gateway is the
    -- only thing that sees it. It was parsed and discarded on every sweep
    -- until today.
    --
    -- EPOCH-KEYED, because a RAM clear or a different cabinet may declare
    -- differently, and a width read off the machine that was wheeled out
    -- is exactly the class of error epochs exist to stop.
    -- AN id AND A synced_at, BECAUSE THE SERVER IS THE ONLY CONSUMER AND
    -- THIS TABLE COULD NOT REACH IT. The other agent's finding, 2026-12-04,
    -- and it was a plain design error here: `drain_tables` picks every
    -- table with BOTH an `id` and a `synced_at`, read from the database
    -- rather than a list -- and this one had neither, so the width was
    -- recorded on the gateway and never sent to the side that does the
    -- arithmetic. A table built for a remote reader and made local-only.
    --
    -- The composite key becomes a UNIQUE constraint so "once per (epoch,
    -- meter)" still holds.
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    synced_at TEXT,
    epoch_id INTEGER NOT NULL,
    meter_code INTEGER NOT NULL,
    bcd_bytes INTEGER NOT NULL,
    -- 2 * bcd_bytes, stored rather than computed so a reader needing the
    -- modulus never has to know the encoding.
    digits INTEGER NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    UNIQUE (epoch_id, meter_code)
);

CREATE TABLE IF NOT EXISTS machine_epochs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    reason TEXT NOT NULL,          -- 'first_seen' | 'ram_clear' | 'machine_changed'
    serial_number TEXT,
    asset_number INTEGER,
    sas_version TEXT,
    detail TEXT,
    acknowledged_at TEXT,          -- set by the CMS, never by the gateway
    -- WHEN THIS ROW'S NAME WAS LAST CONFIRMED BY A READ, not when the row
    -- was written. The other agent's finding, 2026-12-03, and the operator
    -- authorised the field on both sides the same day.
    --
    -- identity_changed() compares only fields BOTH readings carry, so a
    -- cabinet that answers meter polls and gives NO serial and NO asset
    -- produces "no change": the open epoch goes on claiming the PREVIOUS
    -- cabinet, with live meters under it. looks_cleared() does not catch
    -- that (meters differ, they do not go to zero) and the meter-decrease
    -- check only arms a history burst. A host that addresses a cabinet by
    -- its ASSET NUMBER then resolves it to the gateway that has LEFT that
    -- asset, because it is the only one claiming it -- which puts an AFT
    -- credit transfer on the wrong cabinet, and can expel a swap pair.
    --
    -- So the claim carries its own age. A name not re-read since the last
    -- boot or link recovery is NOT a claim, and the server is free to
    -- refuse to act on it. NULL means never confirmed.
    identity_read_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_machine_epochs_unack
    ON machine_epochs (acknowledged_at);

CREATE TABLE IF NOT EXISTS credit_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sampled_at TEXT NOT NULL,
    credits INTEGER NOT NULL,
    -- How many general polls had been spent on this sweep when the sample
    -- was taken. Non-decreasing within a cycle; a large step between two
    -- samples means the sampler was suppressing itself, which is the
    -- design working rather than a gap in the data.
    heartbeats INTEGER NOT NULL,
    -- WHICH CABINET'S CREDIT THIS IS. `play_sessions.credit_now()` prefers
    -- this gauge to C-7's because it is the fresher of the two, so without
    -- this column the preference survives a cabinet swap -- MEASURED
    -- 2026-12-03: 247 was pulled with 38,000 credits on the clock, 244 was
    -- wheeled in reporting 0, and `credit_now()` answered 38,000 until the
    -- sampler next fired. A money-in on 244 would then have opened a
    -- session believing there was money on the machine, and S-01 could not
    -- have closed it.
    --
    -- Deriving it from `sampled_at` against `machine_epochs.started_at`
    -- was the cheaper option and was rejected: an A9126 has no
    -- battery-backed clock, so a gateway that boots, samples, and then
    -- takes an NTP step has timestamps that do not order. An explicit
    -- epoch is immune to the clock.
    epoch_id INTEGER,
    -- Operator, 2026-11-18: every table that CAN be drained and pruned
    -- should be. Without this the ACK rule has nothing to attach to and the
    -- table can never be bounded, however much it holds.
    synced_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_credit_samples_at ON credit_samples (sampled_at);

CREATE TABLE IF NOT EXISTS machine_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    exception_code INTEGER NOT NULL,
    description TEXT NOT NULL,
    -- 'cycle', 'heartbeat', 'rte' (the event a general poll returned under
    -- real time event mode) or 'rte-interleaved' (an event that arrived in
    -- place of a LONG poll's response, per 12.3, and was collected by the
    -- client rather than discarded).
    source TEXT NOT NULL,
    -- The decoded Table 12.5 data, as JSON, for events that carry any.
    -- NULL under ordinary polling, where an exception is a bare code with
    -- no payload at all -- which is the whole reason RTE exists.
    rte_fields TEXT,
    -- WHICH CABINET. `assign-range` cuts a hand-cut range at an event's
    -- time and then looks for a meter reading before it, both by time
    -- today (the other agent, 2026-12-06), so an event from the previous
    -- cabinet can anchor this one's range. A gateway keeps its database
    -- when it is moved between machines.
    --
    -- NULL when the poller has not resolved its epoch yet -- the first
    -- cycle of a run reads identity before it polls, but an exception
    -- drained by a heartbeat can reach here with `state` unset. NULL
    -- means "unknown", which every reader on both sides treats as an
    -- absence rather than as evidence of a change.
    epoch_id INTEGER,
    synced_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_machine_events_at ON machine_events (occurred_at);

-- THE SAS LINK, AS A GAUGE OF NOW. One row, replaced in place.
--
-- The heartbeat already reported egm_status.online, derived from how stale
-- meters_current is. That conflates two situations the server must tell
-- apart:
--
--   the poller is ALIVE and fighting to reopen the port (cable out)
--   the poller is GONE and systemd is restarting it
--
-- Both leave meters_current stale, and they need different responses: the
-- first is a cable somebody should look at, the second is a gateway that
-- may not come back. Only the poller knows which, and until now it had
-- nowhere to say so.
--
-- NO synced_at AND NO id, deliberately: drain_tables() ships a table only
-- if it has both, so this cannot be drained as history. It is a gauge, and
-- a gauge shipped as events would tell the server the link went down
-- repeatedly when it went down once.
--
-- Written only on a STATE CHANGE, not every cycle. A floor gateway's
-- binding constraint is flash write endurance, and in steady state this
-- table is written once -- when the link first comes up.
CREATE TABLE IF NOT EXISTS sas_link_status (
    one INTEGER PRIMARY KEY CHECK (one = 1),
    state TEXT NOT NULL,          -- 'up' | 'reconnecting' | 'down'
    since TEXT NOT NULL,          -- when this state began
    updated_at TEXT NOT NULL,
    attempt INTEGER,              -- reconnect attempt, when reconnecting
    max_attempts INTEGER,
    detail TEXT,
    -- A SINGLE-ROW STATE TABLE, so this says which cabinet the state is
    -- ABOUT, and it is refreshed on conflict rather than kept from the
    -- first write -- keeping the first would pin a swapped-out cabinet
    -- for ever.
    epoch_id INTEGER
);

-- What a full interrogation found, on first connect and after a comms gap
-- long enough for someone to have moved the cable.
--
-- The trigger is a PHYSICAL-ACT threshold, not a data-loss one. Events are
-- already gone after ~8 seconds of silence on a played machine (§2.2.1's
-- 20-element queue against ~2.4 exceptions/sec), and no sweep brings them
-- back. What a sweep CAN establish is whether the thing now answering is
-- the same machine, configured the same way, as the thing that was
-- answering before -- and unplugging a cable, walking to another cabinet
-- and plugging in takes far longer than 30 seconds.
CREATE TABLE IF NOT EXISTS interrogations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    reason TEXT NOT NULL,            -- 'first_connect' | 'comms_restored' | 'options_changed'
    gap_seconds REAL,                -- NULL on first connect
    epoch_id INTEGER,
    serial_number TEXT,
    asset_number INTEGER,
    sas_version TEXT,
    -- Set when this interrogation found a DIFFERENT machine than the one
    -- the previous epoch recorded. The whole point of the exercise.
    machine_changed INTEGER NOT NULL DEFAULT 0,
    identity_note TEXT,
    enabled_features TEXT,           -- JSON, LP 0xA0 Tables 7.14c-e
    -- THE MACHINE-LEVEL CONFIGURATION, from LP 0x1F (Table 7.10). Read
    -- at an interrogation and nowhere else: these change only when the
    -- cabinet is reconfigured, which already opens a new epoch, so this
    -- is exactly the right frequency.
    --
    -- accounting_denomination is the cents-per-credit the C-7 meters are
    -- counted in. It is NOT interrogation_games.denomination, which is
    -- the PER-GAME value and differs per game on a multi-denom cabinet.
    -- The distinction cost a round on the board, and this value was read
    -- nowhere at all until 2026-12-02 -- so a money figure compared
    -- against c7_total_coin_in_credits had no factor to use.
    accounting_denomination INTEGER,
    -- The machine's max bet: the fallback for the over-max check when no
    -- game has been selected yet. Per-game max bets live in
    -- interrogation_games.max_bet and are preferred over this.
    machine_max_bet INTEGER,
    machine_game_id TEXT,
    machine_paytable_id TEXT,
    games_found INTEGER,
    ticket_out_records INTEGER,
    last_redeemed TEXT,              -- JSON, LP 0x71/FF
    duration_seconds REAL,
    note TEXT,
    -- DRAINS. gateway/client.py:drain_tables() ships every table that has
    -- BOTH `id` and `synced_at`, read from the database rather than a list,
    -- so this column is the whole subscription. Without it this table stayed
    -- on the gateway -- while the crash handler in main() told the reader
    -- that a crash loop "shows up on the server as a burst of first_connect".
    -- It did not. A headless gateway whose technicians have no SSH has no
    -- other way to say it is restarting; found 2026-11-16 when the query to
    -- confirm that claim returned `no such column: synced_at`.
    synced_at TEXT
);

CREATE TABLE IF NOT EXISTS interrogation_games (
    interrogation_id INTEGER NOT NULL REFERENCES interrogations(id) ON DELETE CASCADE,
    game_number INTEGER NOT NULL,
    -- LP 0x53
    game_id TEXT,
    additional_id TEXT,
    denomination INTEGER,
    max_bet INTEGER,
    progressive_group INTEGER,
    game_options INTEGER,
    paytable_id TEXT,
    base_percentage TEXT,
    -- LP 0xB5, which carries the human-readable names 0x53 does not
    game_name TEXT,
    paytable_name TEXT,
    progressive_levels INTEGER,
    wager_categories INTEGER,
    -- REDUNDANT BY NORMALISATION, and carried anyway on his rule that every
    -- row written carries the current epoch. `interrogations` is the
    -- AUTHORITY if the two ever disagree: this row's parent is one join away
    -- and was stamped in the same cycle.
    epoch_id INTEGER,
    PRIMARY KEY (interrogation_id, game_number)
);

CREATE TABLE IF NOT EXISTS poll_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    poll_name TEXT NOT NULL,
    error_type TEXT NOT NULL,
    message TEXT,
    -- This table spikes: handover §1 records 1,302 rows in one hour when the
    -- pool-age alert wrote one every cycle. Nothing bounded it.
    synced_at TEXT,
    -- WHICH CABINET THIS DIAGNOSTIC CAME FROM, and it took three attempts
    -- to get here, which is worth recording because the two wrong ones are
    -- both tempting.
    --
    -- A SUBQUERY IN THE INSERT was first, since 31 sites in nine
    -- indentation shapes made rewriting only the SQL attractive -- it left
    -- every parameter tuple untouched. It is WRONG: a statement naming
    -- machine_epochs fails to PREPARE wherever that table is absent,
    -- `_record_poll_error` swallows sqlite3.Error by design, and the
    -- diagnostic was therefore silently LOST rather than written without
    -- its epoch. Two tests caught it. Exactly the failure that helper's own
    -- docstring warns about: "a diagnostic that raises while recording a
    -- fault turns one problem into two".
    --
    -- A COLUMN WITH NOTHING WRITING IT was second, and the guard test
    -- rejected it: a column nobody fills is worse than none, because a
    -- reader cannot tell "this table does not track epochs" from "this
    -- row's epoch was forgotten". §35's ambiguity with the sign flipped.
    --
    -- So: a Python value from current_epoch_id(), which answers None on a
    -- missing table instead of raising, at all 31 sites. Control flow
    -- untouched -- no site's try/except changed -- and the suite is the
    -- proof.
    epoch_id INTEGER
);

-- WHY A RUN ENDED, written to the DATABASE rather than to stdout.
--
-- 2026-11-08: the operator asked why the previous soak stopped. The poller
-- prints its reason on every exit path -- "Stopped (signal 15)", a
-- traceback, a serial-port message -- and prints it to the nohup log, which
-- was gone. So a six-day run ended for a reason that existed, was written
-- down, and could not be recovered. The database survived; the one line
-- that mattered did not.
--
-- THE ABSENCE OF A ROW IS THE FINDING. A clean stop, a caught signal, an
-- unhandled exception and a serial failure can all write 'stopped'. SIGKILL
-- cannot -- not an OOM kill, not `kill -9`, not a power cut. So a 'started'
-- row with no matching 'stopped' is positive evidence that the process was
-- ended by something it could not catch, which is exactly the distinction
-- nobody could make about 2026-11-08T17:16.
-- ONE ROW, AND IT OUTLIVES THE PROCESS THAT WROTE IT.
--
-- --disable-gaming-until-c7-verdict sends LP 0x01 and relies on a
-- timer to send LP 0x02 -- a timer that exists only inside a RUNNING
-- poller. SIGKILL, a systemd watchdog abort or a power cut skips the
-- teardown, and the NEXT process has a fresh PollState: it would not undo
-- a lockout it has no record of placing, while it WOULD arm another. LP
-- 0x01 on every restart and LP 0x02 never.
--
-- Not poller_lifecycle, which db_maintain prunes. A cabinet locked out of
-- play must not become playable again because its evidence aged out.
-- A POSITIVE Table C-7 VERDICT, KEYED ON THE CABINET -- NOT ON THE EPOCH.
--
-- Operator, 2026-11-29: "if the machine had already given VERIFIED
-- before, and if interrogation verifies that the machine is the same
-- machine; then we don't have to verify C7 again."
--
-- NOT THE EPOCH, and his own server log is why. An epoch is an unbroken
-- run of OBSERVATION, not a cabinet: a cable out for forty seconds ends
-- one, and `epoch 5 (comms_restored) on the same cabinet` is exactly
-- that. The in-memory check at c7_verified_epoch carries the comment "A
-- DIFFERENT CABINET, OR THE SAME ONE CLEARED, EARNS ITS OWN TRUST" --
-- which is right, and is not what keying on epoch_id implements.
--
--   poller restart   same key   KEEP   nothing about the cabinet changed
--   comms gap        same key   KEEP   events lost, firmware identical
--   RAM CLEAR        same key   KEEP   see below -- the operator was right
--   firmware update  new key    DROP   a different sas_version
--   machine swap     new key    DROP   a different serial or asset
--
-- A RAM CLEAR DOES NOT FORFEIT IT, and this file said the opposite for
-- about an hour. Operator, 2026-11-29: "i think keeping a verdict across
-- a RAM clear isn't wrong.. Because the machine's c7 is still reliable,
-- because it is proven to give c7 correctly.. Am I wrong?"
--
-- He is not. The verification tests whether the FIRMWARE encodes and
-- reports meters correctly; a clear zeroes the VALUES and leaves the
-- firmware alone. The argument for dropping it came from
-- C7_VERIFY_MIN_NONZERO's comment -- "a RAM-cleared cabinet reads zero
-- on all eight, and zero equals zero" -- but that says a verdict cannot
-- be REACHED on zeros, not that one earned on real numbers becomes
-- false.
--
-- And dropping it costs more than it protects. After a clear every
-- meter is zero, so the cabinet CANNOT re-verify until money moves --
-- the operator's bill in, ticket out, ticket in. Forfeiting the verdict
-- there means the lockout times out with no answer and the cabinet runs
-- on the LP 0x2F fallback until somebody finishes that test, at
-- commissioning, which is the worst moment to be slow.
--
-- sas_version IS in the key, because a clear is usually a technician
-- inside the machine and the same visit can bring new firmware. A pure
-- clear keeps the verdict; a reflash that changes the reported version
-- earns a fresh one.
--
-- AND IT IS REVOCABLE, which is what makes this safe rather than
-- optimistic: if a cleared cabinet's C-7 is wrong after all, the first
-- quiet full sweep with non-zero meters disagrees and revokes it.
--
-- ONLY POSITIVE VERDICTS ARE STORED, which gives the operator's second
-- case for free: a cabinet that never verified, or was distrusted, has
-- no row and is re-tested on the next connection.
CREATE TABLE IF NOT EXISTS c7_verdicts (
    serial_number TEXT NOT NULL,
    asset_number  TEXT NOT NULL,
    sas_version   TEXT NOT NULL,
    verified_at   TEXT NOT NULL,
    epoch_id      INTEGER,
    detail        TEXT,
    PRIMARY KEY (serial_number, asset_number, sas_version)
);

CREATE TABLE IF NOT EXISTS play_lockout (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    locked_at TEXT,               -- NULL: no lockout is held by this gateway
    pid INTEGER,
    reason TEXT,
    -- A SINGLE-ROW STATE TABLE, so this says which cabinet the state is
    -- ABOUT, and it is refreshed on conflict rather than kept from the
    -- first write -- keeping the first would pin a swapped-out cabinet
    -- for ever.
    epoch_id INTEGER
);

-- THE FRAMING STATE, ACROSS RESTARTS, because the fault IS a restart loop.
--
-- A cabinet left in real time event mode answers every general poll with
-- its own address byte, and LP 0x0E 00 -- the command to leave that mode
-- -- is a long poll like any other, so Section 12.3 lets a queued event
-- pre-empt it. On a cabinet in continuous play the escape is pre-empted
-- every time: the busier the machine, the less able the gateway is to get
-- out. recover_stuck_rte() detected and reported this correctly on
-- 2026-11-29 and then the run died and systemd started another, which
-- detected and reported it again, for as long as it took somebody to
-- look.
--
-- An in-memory counter cannot see that, because every restart gets a new
-- memory. The count has to be on disk or it counts to one for ever.
CREATE TABLE IF NOT EXISTS rte_framing (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    consecutive_stuck INTEGER NOT NULL DEFAULT 0,
    first_stuck_at TEXT,          -- when the current run of stuck starts began
    last_stuck_at TEXT,
    last_code INTEGER,            -- the general-poll byte that gave it away
    escalated_at TEXT,            -- set once, so the alert is raised not repeated per start
    -- THE MID-RUN ESCAPE'S STATE, AND IT DRAINS. His requirement,
    -- 2026-12-09: "I also want server to try a remote reboot on the
    -- gateway before it notifies the staff and server only notifies if
    -- only remote reboot also cannot resolve the issue. And also a
    -- successful reboot and resolution will be notification for
    -- bookkeeping."
    --
    -- NONE OF THAT WAS POSSIBLE, because this table had no `synced_at`
    -- and so never left the gateway: the server could not know the
    -- gateway had given up, so it could not try a reboot, so the only
    -- escalation available was the one that sends a person. `synced_at`
    -- below is what makes the whole sequence buildable.
    escape_attempts INTEGER NOT NULL DEFAULT 0,
    -- SET ONCE AND SURVIVES A RESTART, which is the point. The gateway
    -- concluded this cabinet needs a power cycle; a reboot does not undo
    -- that conclusion. Without it on disk, a reboot would reset the
    -- in-memory counter, the poller would spend three more lockouts
    -- re-reaching the same conclusion, and the server would see a fresh
    -- "exhausted" and reboot again -- a loop that disables a gaming
    -- machine on every turn. Cleared only by a RECOVERY.
    exhausted_at TEXT,
    recovered_at TEXT,
    -- 'startup' or 'midrun': WHICH PATH CLEARED IT. The gateway cannot
    -- know the server rebooted it, but it does know whether the cure
    -- came from a fresh start or from the running poller -- so a
    -- `recovered_by = 'startup'` after the server issued a reboot IS the
    -- server's bookkeeping fact, without the gateway being told anything.
    recovered_by TEXT,
    recoveries INTEGER NOT NULL DEFAULT 0,
    -- THE GATEWAY'S OWN SERVICE RESTART, spent once per `exhausted_at`.
    --
    -- Operator, 2026-12-09: "Service restart can be automated on
    -- gateways, but power cycle should only be done by server", and on
    -- which side the restart belongs: "Moving it means an offline gateway
    -- can still try a restart, but it is a poller change for Opus and the
    -- server only learns of it afterwards."
    --
    -- THAT LAST CLAUSE IS WHY THIS IS ON DISK. The restart kills the
    -- process that asked for it, so an in-memory flag cannot remember it
    -- was asked -- and a gateway that forgot would ask again the moment it
    -- came back, for ever, on a cabinet that is still stuck. Written
    -- BEFORE the request file, like `play_lockout` is written before the
    -- lockout it describes.
    --
    -- Cleared by a RECOVERY and by a cabinet swap, and by nothing else.
    self_restart_at TEXT,
    -- AND THE OTHER OUTCOME, RECORDED RATHER THAN INFERRED FROM A NULL.
    --
    -- The other agent's release point, 2026-12-09: a gateway still on the
    -- older poller never writes `self_restart_at`, so a server reading
    -- "`exhausted_at` set, `self_restart_at` NULL" as "it could not
    -- restart itself" power-cycles every un-upgraded gateway on its first
    -- stuck cabinet. Their answer was to ship server and poller in one
    -- release, which is right and is also a rule that can be broken once.
    --
    -- THE CAUSE IS THIS COLUMN MEANING THREE THINGS AT ONCE: "an old
    -- poller wrote this row", "nothing has been attempted" and "it tried
    -- and could not" were one value. Now only the last is recorded here,
    -- so NULL on both means NO INFORMATION and the server's own restart
    -- rung -- the behaviour before any of this -- is the safe default.
    --
    -- ONLY THE PERMANENT CASE. No root helper on the box is a fact about
    -- the box and will not change on the next episode. An installer busy
    -- with a release is NOT recorded, because a release restarts the
    -- poller itself and a power cycle across an install is the one thing
    -- least wanted -- the other agent's own objection of 20:17, and it
    -- was a good one.
    self_restart_failed_at TEXT,
    -- SO THE ROW REACHES THE SERVER AT ALL. Every write below sets this
    -- back to NULL, because a changed row is a row the server has not
    -- seen: `drain_tables()` takes every table with both `id` and
    -- `synced_at`, so this one travels from the moment the column exists.
    synced_at TEXT,
    -- A SINGLE-ROW STATE TABLE, so this says which cabinet the state is
    -- ABOUT, and it is refreshed on conflict rather than kept from the
    -- first write -- keeping the first would pin a swapped-out cabinet
    -- for ever.
    epoch_id INTEGER
);

-- THE INVARIANT IN THE SCHEMA INSTEAD OF IN FOUR WRITERS' DISCIPLINE.
--
-- THE FIRST TRIGGER IN THIS FILE, and it is here because on 2026-12-09
-- FOUR separate writers to this one table were each found to have changed
-- the row and left `synced_at` alone, so the server was never sent the
-- change. A table that drains on `synced_at IS NULL` has an invariant that
-- EVERY write must clear it, and SQLite does not enforce it. Three of the
-- four fell to one sweep; the fourth survived it because it is a SECOND
-- statement in a function whose first statement already cleared it. That is
-- the shape a fifth will have too. The other agent, who consumes this row,
-- asked for the trigger over four careful writers.
--
-- THE WRITERS STILL CLEAR IT THEMSELVES, deliberately. This changes no
-- behaviour today -- it is the net for the write nobody has written yet,
-- and a call site that says what it does is still worth reading.
--
-- THE EXCLUSION IS THE WHOLE DIFFICULTY. The DRAIN's own UPDATE is what
-- SETS `synced_at`; firing on that would undo it, the row would never be
-- markable as sent, and it would drain for ever. So the trigger fires only
-- where `synced_at` came out of the UPDATE unchanged AND is not already
-- NULL:
--
--   drain marks sent    NULL -> 'ts'   'ts' IS NULL       -> false, silent
--   writer leaves it    'ts' -> 'ts'   true AND NOT NULL  -> FIRES
--   writer already NULL NULL -> NULL   NULL IS NOT NULL   -> false, silent
--   writer clears it    'ts' -> NULL   NULL IS 'ts'       -> false, silent
--
-- `AND NEW.synced_at IS NOT NULL` is not tidiness: it makes the trigger
-- safe whatever `PRAGMA recursive_triggers` is set to. The body's own
-- UPDATE lands in the fourth row of that table, which does not fire, so
-- there is no recursion even with recursion enabled. SQLite's default is
-- off, and relying on a default is what the fourth writer taught us not
-- to do.
CREATE TRIGGER IF NOT EXISTS rte_framing_unsent_on_change
AFTER UPDATE ON rte_framing
WHEN NEW.synced_at IS OLD.synced_at AND NEW.synced_at IS NOT NULL
BEGIN
    UPDATE rte_framing SET synced_at = NULL WHERE id = NEW.id;
END;

CREATE TABLE IF NOT EXISTS poller_lifecycle (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    event TEXT NOT NULL,          -- 'started' | 'stopped'
    reason TEXT,                  -- 'signal 15', an exception repr, 'end of run'
    pid INTEGER,
    argv TEXT,
    -- DRAINS, for the same reason interrogations does, and it is the better
    -- of the two signals: it carries the REASON a run ended ('signal 15', an
    -- exception repr) and the argv it ran with. An interrogation burst says
    -- only that something restarted; this says what killed it and how it was
    -- configured, which is the difference between "the gateway is flapping"
    -- and "the gateway is flapping on a NameError in the meter sweep".
    synced_at TEXT,
    epoch_id INTEGER           -- which cabinet; see handpay_queue's note
);

CREATE TABLE IF NOT EXISTS ticket_out_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL,
    buffer_index INTEGER,
    validation_type INTEGER,
    ticket_date TEXT,
    ticket_time TEXT,
    validation_number INTEGER NOT NULL,
    amount_cents INTEGER,
    ticket_number INTEGER,
    validation_system_id INTEGER,
    expiration TEXT,
    pool_id INTEGER,
    synced_at TEXT,
    -- STAMPED AT FIRST SIGHT AND NEVER RESTAMPED, which his lab test
    -- settled on 2026-12-03: tickets printed while the old gateway was off
    -- the network reached the server through the NEW gateway about 20 s
    -- after its interrogation, showed Open, and were redeemed. The 0x4D
    -- buffer lives in the CABINET, so a row first read after a swap was
    -- printed by the cabinet the gateway is on now. `INSERT OR IGNORE`
    -- gives "never restamped" for nothing: a row already held is skipped.
    epoch_id INTEGER,
    UNIQUE(validation_number, ticket_date, ticket_time)
);

CREATE TABLE IF NOT EXISTS ticket_in_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL,
    amount_cents INTEGER,
    parsing_code INTEGER,
    validation_data_hex TEXT,
    -- NULL unless --lab-ticket-authority answered this one. What the
    -- gateway told the machine, and what the machine said back: the
    -- decision is not recoverable from the meters afterwards, because a
    -- denied ticket moves nothing at all.
    authority_decision TEXT,
    synced_at TEXT,
    epoch_id INTEGER           -- which cabinet; see handpay_queue's note
);

CREATE TABLE IF NOT EXISTS ticket_in_completions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL,
    machine_status INTEGER,
    amount_cents INTEGER,
    parsing_code INTEGER,
    validation_data_hex TEXT,
    synced_at TEXT,
    epoch_id INTEGER           -- which cabinet; see handpay_queue's note
);

-- The most recent reading that actually ran the Table C-7 sweep.
--
-- With --table-c7-interval the c7_* columns are populated on some cycles and
-- NULL on the rest, NULL meaning "not read this cycle" exactly as it does for
-- an unsupported meter. That is the honest representation and an awkward one
-- to query, so this view hides the awkwardness without hiding the fact: it
-- returns the newest row where the sweep genuinely ran, carrying its own
-- polled_at, so a consumer can see how old the reading is instead of assuming
-- it is current.
--
-- c7_total_coin_in_credits is the probe column because code 0000 is the first
-- meter in Table C-7 and every machine implements it: a machine that answered
-- the sweep at all answered that one. Both tables are searched because
-- meters_current holds one row and ring mode writes history at its own
-- cadence, so either may hold the newest sweep.
CREATE VIEW IF NOT EXISTS latest_c7_meters AS
    SELECT * FROM (
        SELECT * FROM meters_current WHERE c7_total_coin_in_credits IS NOT NULL
        UNION ALL
        SELECT * FROM meters_history WHERE c7_total_coin_in_credits IS NOT NULL
    )
    ORDER BY polled_at DESC, id DESC
    LIMIT 1;

-- Exception 0x69, AFT transfer complete, and what the acknowledging
-- interrogation found. §8.8 makes acknowledging MANDATORY rather than
-- optional: "if the host does not respond with a proper interrogation poll,
-- the gaming machine must reissue exception 69 every 15 seconds until the
-- host polls for and acknowledges the completion status" -- measured at 15.2s
-- on an EGT Premier. And 0x69 is a PRIORITY exception, so it bypasses the
-- §2.2.1 queue and is delivered ahead of everything waiting: an
-- unacknowledged transfer puts a permanent 15-second beat at the FRONT of the
-- stream and pushes real events further back.
--
-- The amounts are recorded as the machine reported them, not as this tool
-- asked for them, because a partial transfer is the case where the two differ
-- and the difference is the whole point of reading it back.
CREATE TABLE IF NOT EXISTS aft_transfer_completions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL,
    buffer_position INTEGER,
    transfer_status INTEGER,
    receipt_status INTEGER,
    transfer_type INTEGER,
    cashable_amount INTEGER,
    restricted_amount INTEGER,
    nonrestricted_amount INTEGER,
    transaction_id TEXT,
    transaction_date TEXT,
    transaction_time TEXT,
    asset_number INTEGER,
    note TEXT,
    synced_at TEXT,
    epoch_id INTEGER           -- which cabinet; see handpay_queue's note
);

CREATE TABLE IF NOT EXISTS handpay_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL,
    progressive_group INTEGER,
    level INTEGER,
    amount INTEGER,
    partial_pay INTEGER,
    reset_id INTEGER,
    all_zeros INTEGER NOT NULL,
    synced_at TEXT,
    -- WHICH CABINET THIS ROW CAME FROM. His rule, 2026-12-03: "all tables
    -- should have the same current epoch numbers written into every raw
    -- that's being written", and on being shown that five money tables had
    -- no column at all: "yes my rule should still be applied to those
    -- tables, because it replaces a guess with a recorded fact."
    --
    -- The guess it replaces is the SERVER's. Until now these rows reached
    -- `ingest` with no epoch and were placed BY TIME, from captured_at
    -- against the epochs the gateway had reported -- wrong for any row
    -- captured between a cable moving and the new epoch opening. Resolved
    -- here from machine_epochs at the moment of the insert, so the row
    -- carries the fact instead.
    epoch_id INTEGER
);

CREATE TABLE IF NOT EXISTS stream_gaps (
    -- EVERY TIME THE EVENT STREAM FAILED ITS OWN ARITHMETIC.
    --
    -- §12.5.3 puts the coin-in meter INSIDE every game-start event, after
    -- the wager. So two consecutive starts must differ by exactly the later
    -- one's wager, and when they do not, a game start went missing and the
    -- excess says how much was wagered in it.
    --
    -- This needs no meters at all, which is the point: it is the one check
    -- that can run on every single event and tell the operator, while he is
    -- standing there, that RTE and the meters have diverged. It found nine
    -- lost game starts on 2026-11-06 -- three hours after they happened,
    -- because nothing ran it until somebody asked by hand.
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    detected_at TEXT NOT NULL,
    previous_at TEXT,
    previous_coin_in INTEGER,
    this_coin_in INTEGER,
    this_wager INTEGER,
    unexplained_credits INTEGER NOT NULL,
    -- WHICH CABINET. The other agent's reader places each of these inside
    -- a segment BY TIME to flag it (§12.9), so without this a gap from
    -- one cabinet can flag the next one's segment. A gateway keeps its
    -- database when it is moved, and the epoch is where that boundary is
    -- recorded. Their note on `epoch_for` is why the row says it rather
    -- than the server inferring it: the walk over `started_at` is the
    -- only route without this column, and a gateway whose clock stepped
    -- backwards wrote its epochs out of order -- which they have seen.
    epoch_id INTEGER,
    synced_at TEXT
);

CREATE TABLE IF NOT EXISTS lab_auto_actions (
    -- EVERY TIME THIS POLLER MOVED MONEY OR ANSWERED A MONEY REQUEST. The
    -- audit trail for anything on this gateway with a financial effect.
    --
    -- THE NAME IS NOW WRONG and is kept on purpose. It was written when the
    -- only writers were the lab auto-credit and auto-handpay-reset flags,
    -- which were removed on 2026-11-15 with the lab ticket authority
    -- (MIGRATION-SPEC-AMENDMENTS A27). What writes here now is the SERVER
    -- path: --allow-server-aft credit pushes and --decline-aft-cashout
    -- refusals, neither of which is lab-only. Renaming it is a schema change
    -- that the server's drain and retention config have to move with, so it
    -- waits for a release where both ends change together rather than being
    -- done quietly here. Read it as money_actions.
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    action TEXT NOT NULL,          -- 'handpay_reset' | 'aft_credit'
    detail TEXT,
    outcome TEXT,
    synced_at TEXT,
    epoch_id INTEGER           -- which cabinet; see handpay_queue's note
);
-- pool_fills, injected from POOL_FILLS_DDL. pool_replace.py has to create
-- it too, on a database that predates it, and one definition is the only
-- way the writers agree on its shape.
{POOL_FILLS_DDL}

CREATE TABLE IF NOT EXISTS validation_pool (
    validation_number INTEGER PRIMARY KEY,
    validation_system_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'available',
    issued_at TEXT,
    assigned_at TEXT,
    assigned_amount_cents INTEGER,
    -- issue_seq: the per-gateway order numbers were issued in, and what the
    -- assignment orders by. issued_at TIES INSIDE A BATCH -- every row of
    -- one top-up shares a timestamp to the second -- so ordering by it
    -- alone falls through to validation_number, i.e. numeric order, the one
    -- order §11.2 forbids. Spec change 2026-11-12, rule 3.
    issue_seq INTEGER,
    -- WHICH CABINET'S GATEWAY MINTED THIS NUMBER. A pool travels with the
    -- gateway, not the cabinet, so this says where it was issued and never
    -- where it was spent.
    epoch_id INTEGER
);

-- THE INBOUND COMMAND CHANNEL. Every other table in this schema is
-- OUTBOUND -- the gateway writes, a server drains. validation_pool is
-- inbound but it is DATA, not a command: nobody is waiting on it.
--
-- WfA ("Waiting for Amount") is the flow that needs the other direction. The
-- server holds a ticket's validation number from the pool but not its value,
-- because the dispense-detail drain never arrived -- the micro-PC-to-server
-- LAN was down when the ticket printed, and dispense is deliberately
-- local-only so it keeps working when that link is down. A cashier then
-- scans the ticket at the cage and somebody has to ask the EGM what it was
-- worth, right now, with a customer waiting.
--
-- So: a server INSERTs a row here and polls it for an answer. The poller
-- owns the serial port and is the only process that can speak to the
-- cabinet (one port, one master), so the request has to come to it.
--
-- STATES. pending -> claimed -> done | failed | expired. A request is never
-- deleted by the poller; the server reads its own answer and is responsible
-- for retention.
--
-- WHY A TABLE AND NOT A SOCKET. The database is already WAL, already
-- durable across a power cut, already the thing the server drains, and
-- already has a busy timeout. A socket would need its own lifecycle, its
-- own restart semantics and its own audit trail. A request that survives a
-- gateway reboot and can be read afterwards is worth more than a few
-- milliseconds.
CREATE TABLE IF NOT EXISTS host_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- When the SERVER wrote the row. The end-to-end budget is measured from
    -- here, not from when the poller noticed.
    requested_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    validation_number INTEGER,
    -- The hard budget for this request in milliseconds. Past it the poller
    -- stops spending poll slots and marks the row expired: a cashier who has
    -- already given up must not still be costing the event stream.
    deadline_ms INTEGER NOT NULL DEFAULT 1000,
    state TEXT NOT NULL DEFAULT 'pending',
    claimed_at TEXT,
    completed_at TEXT,
    -- 'local'      -- answered from ticket_out_history, ZERO poll slots
    -- 'buffer-walk'-- answered by walking LP 0x4D, one slot per index
    -- 'cache'      -- a repeat inside the 10 s pull cap, served from the
    --                 previous answer rather than pulling again
    served_from TEXT,
    -- What this request COST the event stream. The number that decides
    -- whether on-demand pulls are affordable on a busy floor.
    polls_spent INTEGER NOT NULL DEFAULT 0,
    -- Measured, so p95 is a measurement and not a claim.
    latency_ms INTEGER,
    amount_cents INTEGER,
    result_json TEXT,
    -- What the SERVER asked for, as opposed to what came back. A WfA pull
    -- needs only validation_number; an AFT push needs three amounts, a
    -- pool and an expiration, and inventing a column per field would make
    -- this table grow with every request kind.
    request_json TEXT,
    error TEXT,
    synced_at TEXT
);

-- The poller asks "is there anything pending" at every poll-slot boundary,
-- so that lookup must never scan.
CREATE INDEX IF NOT EXISTS idx_host_requests_pending
    ON host_requests (state, id);

-- Ticket-in history: the two raw capture tables above, correlated into one
-- row per ticket-in cycle. DROP+CREATE rather than IF NOT EXISTS because a
-- view holds no data -- recreating it costs nothing and guarantees an older
-- database gets the current definition, which is exactly the migration
-- problem a *table* would have (see MANUAL.md 6.3 on column order).
--
-- Deliberately a view, not a table: correlation here is best-effort by
-- nature (a 0x68 can arrive with machine_status FF and empty validation
-- data, leaving nothing to join on; a 0x67 can be missed entirely if this
-- tool started mid-cycle or the machine's exception buffer overflowed).
-- The raw tables stay the append-only record of what the wire actually
-- said; a wrong guess here can be redefined, a wrong guess written into a
-- column cannot.
DROP VIEW IF EXISTS ticket_in_history;
CREATE VIEW ticket_in_history AS
    -- Every completion, joined to the most recent *preceding* insert
    -- carrying the same validation number. Driving from completions keeps
    -- this one-to-one: a ticket rejected and re-inserted (same validation
    -- number twice) would otherwise be claimed by both inserts.
    SELECT
        e.captured_at AS inserted_at,
        COALESCE(NULLIF(c.validation_data_hex, ''), e.validation_data_hex) AS validation_number,
        COALESCE(e.amount_cents, c.amount_cents) AS amount_cents,
        c.captured_at AS completed_at,
        c.machine_status AS machine_status,
        CASE c.machine_status >> 5
            WHEN 0 THEN 'redeemed'
            WHEN 1 THEN 'waiting for long poll 71'
            WHEN 2 THEN 'redemption pending'
            WHEN 4 THEN 'rejected'
            WHEN 6 THEN 'incompatible with current cycle'
            WHEN 7 THEN 'no validation information'
            ELSE 'unknown'
        END AS outcome,
        e.id AS event_id,
        c.id AS completion_id
    FROM ticket_in_completions c
    LEFT JOIN ticket_in_events e
        ON e.id = (
            -- Ordered by captured_at, NOT by id: the two tables have
            -- independent AUTOINCREMENT sequences, so event id 1 and
            -- completion id 1 say nothing about which happened first.
            -- captured_at is ISO-8601 UTC, so string order is time order.
            SELECT e2.id FROM ticket_in_events e2
            WHERE e2.validation_data_hex = c.validation_data_hex
              AND c.validation_data_hex <> ''
              AND e2.captured_at <= c.captured_at
            ORDER BY e2.captured_at DESC, e2.id DESC
            LIMIT 1
        )
    UNION ALL
    -- Inserts that no completion claimed: still in escrow, rejected before
    -- a redemption cycle started, or superseded by a later insert of the
    -- same ticket. Kept visible rather than dropped -- a history that
    -- silently omits a ticket that went in is worse than one that says
    -- "went in, never saw it finish".
    SELECT
        e.captured_at, e.validation_data_hex, e.amount_cents,
        NULL, NULL, 'awaiting completion', e.id, NULL
    FROM ticket_in_events e
    WHERE NOT EXISTS (
        SELECT 1 FROM ticket_in_completions c2
        WHERE c2.validation_data_hex = e.validation_data_hex
          AND c2.validation_data_hex <> ''
          AND c2.captured_at >= e.captured_at
          AND e.id = (
              SELECT e3.id FROM ticket_in_events e3
              WHERE e3.validation_data_hex = c2.validation_data_hex
                AND e3.captured_at <= c2.captured_at
              ORDER BY e3.captured_at DESC, e3.id DESC
              LIMIT 1
          )
    );
"""
# meters_current always holds exactly one row (id=1, INSERT OR REPLACE) —
# most consumers only ever want the latest value, and a one-row table
# makes that a trivial read instead of an ORDER BY over a growing log.
#
# meters_history is the diagnostic time series. In ring mode it's capped
# at HistoryConfig.cap rows (oldest evicted) and written at most once per
# HistoryConfig.interval seconds, decoupled from --interval (the poll
# rate) — except during a burst (see burst_count), when it's written
# every cycle at full resolution. In append mode it's unbounded and
# written every cycle, unconditionally: the original behavior, still the
# right one for a lab/stress run on ordinary disk.
#
# Both tables carry ~80 meter columns, generated from ALL_METER_FIELDS
# (see above) rather than hand-typed here — deliberately redundant by
# design, not an accident: LP 0x0F/0x19/0x1C, and most of the "sm_"
# single-meter sweep, independently report several of the same
# underlying counters through entirely different request/response
# exchanges. Three long polls disagreeing about "total coin in" this
# cycle is a real finding; a schema that only kept one of them couldn't
# surface it. ticket_in_*/ticket_out_* (LP 2F) are a different thing
# again from ticket_in_events/ticket_out_history below: those record
# individual transactions (one row per ticket); these columns are
# running totals the machine itself maintains, useful for reconciling
# "does the machine's own count agree with what we captured per-ticket"
# without summing either table. Being ordinary BCD meters, all of these
# roll over exactly like the core six (§8.2) — decode_bcd() has no
# notion of "value decreased," so a wrapped meter is just a normal,
# smaller read, treated as diagnostic burst signal, not an error (except
# the handful of true gauges in GAUGE_METER_FIELDS, where a decrease is
# just normal operation, not a rollover).
#
# ticket_out_history is deduplicated on (validation_number, ticket_date,
# ticket_time) — the startup backfill (non-destructive, by buffer index)
# and the live exception-driven drain (destructive, by "next unread") can
# both observe the same physical ticket, and a ring buffer position gets
# reused over time, so buffer_index alone is not a stable identity.
#
# Neither meters table carries a synced_at column — they're a local
# diagnostic buffer, not a queue, and there's nothing for a sync column
# to mean on a table that's never drained (see §6.6's synced_at
# discussion). ticket_out_history, ticket_in_events and
# ticket_in_completions are different: per Technical v3 §5.9, ticket
# events ARE the event stream ("sas_events — append-only, drained on
# invitation, pruned on confirmed ACK"), so they carry synced_at even
# though this reference tool has no real drain process to ever set it.
# The column exists so a future one can, and so the correct future
# cleanup query is obvious and safe: `DELETE ... WHERE synced_at IS NOT
# NULL` — never a row-count cap, and never anything keyed on age or
# local disk pressure alone. This tool does not implement that deletion
# itself; see the module docstring's note on why sustained disk
# pressure is reported loudly instead of resolved by deleting unsynced
# rows.
#
# ticket_in_completions is a separate table from ticket_in_events, not
# extra columns on it, because nothing in SAS correlates a completion
# (exception 0x68) back to the specific insertion (exception 0x67) that
# started its cycle — no shared ID exists to join on. Both are captured
# as their own append-only log; matching one to the other, if ever
# needed, is a job for whoever consumes this data (by timestamp
# proximity and validation_data_hex), not this tool inventing a
# correlation key SAS itself doesn't provide.
#
# validation_pool is different in kind from every other table here: it's
# not something this tool observes, it's something this tool spends
# from. A row starts 'available' (seeded by --seed-validation-pool, or
# hand-inserted with real numbers, with issued_at set to when it entered
# the pool) and moves to 'assigned' the moment the machine acknowledges
# it (status 0x00 on LP 58) — never reused, and never removed, so
# validation_pool doubles as its own audit trail of what this gateway
# has ever handed out. issued_at backs the pool-age check below (the
# Decisions Annex's D-16): a real server tracks when it minted a batch,
# and issued_at is this lab stand-in's equivalent for locally-seeded
# numbers — see _pool_age_hours() and --pool-age-alert-hours.

# How often the Table C-7 sweep runs, in seconds. 0 means every cycle.
#
# Every cycle is what this used to do, and on an EGT Premier it costs 13 extra
# chunked exchanges -- enough to push a 5-second cycle over its own interval
# ceiling (§2.3.3 caps the poll interval at 5.0s, so a longer interval is not
# available as a remedy). The practical consequence was that the only way to
# stay inside the budget was --skip-table-c7-sweep, which left all ~154 c7_*
# columns NULL forever: the meters were never logged at all.
#
# A cadence is the fix. C-7's extended meters are cumulative lifetime
# counters; nothing in them needs sub-minute resolution, while the core
# meters that DO move fast are still read every cycle. The default is
# therefore a minute rather than every cycle -- strictly more data than
# skipping and strictly less traffic than before.
# 0 = every cycle, because it is the cheapest meter source this gateway
# has and the operator confirmed it on hardware 2026-11-13: "I tried
# table-c7-interval 0. It works better."
DEFAULT_TABLE_C7_INTERVAL = 0.0

# The same cadence, for the two sweeps that never got one.
#
# C-7 got an interval in November because it was the sweep blowing the
# budget. The arithmetic says the priority was backwards:
#
#   sweep                    polls   meters   meters per poll
#   core (every cycle)           8      ~39        4.9
#   single-meter sweep          39       39        1.0
#   validation meters (0x50)    12       24        2.0
#   Table C-7 (0x6F/0xAF)       13      154       11.8
#
# The cheapest sweep per meter is the only one with a cadence, and the
# dearest -- one poll per meter -- runs every cycle. 0 keeps that
# behaviour, which is what these default to: a cadence is a judgement
# about a particular floor, not something to impose on every gateway in
# an upgrade. 1800 is the recommended floor setting.
#
# C-7 IS THE PRIMARY SOURCE. The other two are the fallback.
#
# An earlier version of this comment said SINGLE_METER_COLUMNS and
# TABLE_C7_EXTENDED_COLUMNS "share NOTHING", on the strength of a set
# intersection that compared LongPoll ENUM MEMBERS against COLUMN NAME
# STRINGS and therefore could only ever return zero. It was repeated into
# the interlock, the CLI help, the startup banner and amendment A26
# before anybody measured it.
#
# What is actually true: TABLE_C7_EXTENDED_CODES is
#
#     tuple(c for c in MeterCode if c not in TICKET_METER_CODES)
#
# -- EVERY Table C-7 code bar the ticket ones, not "codes with no
# dedicated long poll". So C-7 largely SUPERSEDES the single-meter sweep.
# Coin in, coin out, drop, jackpot, cancelled credits, games played, won
# and lost are all in both; so are the per-denomination bill meters, 60
# columns of them. Thirteen chunked polls fetch what thirty-nine single
# ones fetch, and about 115 meters besides.
#
# Operator, 2026-11-13: "C7 will poll more frequently than full meter and
# validation intervals. Because as far as I understand, c7 costs less
# than the meter sweeps. Only time we will fallback to other meters is
# going to be if any machine doesn't provide c7 meters in future."
#
# So the defaults follow the arithmetic: C-7 every cycle, the dear sweeps
# on a long cadence. 8 core + 13 C-7 + 1 bill is 22 polls a cycle against
# the 73 that running everything costs.
#
# THE INTERLOCK IS STILL REQUIRED, for a narrower reason than the one
# first given. C-7 is the only CHEAP source, not the only source: a
# cabinet that does not answer LP 0x6F still has those meters behind the
# 39 single polls, and they are then the only way to reach them. So
# decide_c7_support() forces both intervals back to every cycle when it
# turns C-7 off. See --c7-probation-minutes.
#
# 593 AND 293 SUPERSEDE 1800/1800, operator 2026-11-22. Prime by
# convention, like --history-interval 89 and --credit-poll-every 3, so the
# periodic sweeps do not beat against each other and bunch their polls into
# the same cycles. 1800/1800 came from the 2026-11-13 arithmetic that put
# C-7 on every cycle; the shape of that decision stands, only the two
# numbers moved.
DEFAULT_FULL_METER_INTERVAL = 593.0
DEFAULT_VALIDATION_METERS_INTERVAL = 293.0

# How long a run may spend deciding whether this cabinet answers Table C-7
# at all. §4.4 lets a machine ignore a long poll it does not implement, so
# a cabinet without 0x6F does not refuse -- it says nothing, and every
# chunk costs a full timeout. Thirteen of those per sweep is dead air the
# exception queue does not survive, which is why the decision is also
# allowed to come early.
DEFAULT_C7_PROBATION_MINUTES = 10.0
# Empty sweeps before giving up without waiting out the probation window.
# Three, because one can be a machine still booting and two can be a bad
# cable; three in a row with zero codes is the cabinet telling us.
C7_EMPTY_SWEEPS_BEFORE_GIVING_UP = 3

DEFAULT_HISTORY_CAP = 200
DEFAULT_HISTORY_INTERVAL = 60.0
DEFAULT_BURST_COUNT = 10
DEFAULT_GENERAL_POLL_RETRIES = 3
# How many polls the startup drain will spend clearing a pre-existing queue.
# §2.2.1 guarantees at least 20 elements; machines hold more (the lab
# cabinet's is about 35), and a long unattended spell can leave the queue
# full, so this is generous rather than exact. Capped because a machine
# emitting faster than we drain would otherwise never let the run start.
STARTUP_DRAIN_MAX = 64

# How long the link must be down before a recovery is treated as "someone
# may have moved this cable" rather than "a poll was missed".
#
# This is deliberately NOT the data-loss threshold. By §2.2.1's own arithmetic
# the exception queue is gone after about 8 seconds of silence on a machine
# being played, and no amount of sweeping afterwards recovers it. 30 seconds
# is a PHYSICAL-ACT threshold: the time it takes to unplug a cable, walk to
# another cabinet and plug it in. Nobody does that in less.
DEFAULT_COMMS_GAP_SECONDS = 30.0

# How many cycles a FORCED identity check may go unanswered before it gives
# up. A cabinet whose cable was just reconnected is often not ready to answer
# LP 0x54 on the first ask, and §4.4 lets one decline it forever -- so the
# retry has to exist and has to be bounded. Five cycles is about ten seconds
# at the lab interval, and a cabinet that has said nothing by then is one no
# identity check could have identified anyway.
FORCE_IDENTITY_MAX_ATTEMPTS = 5

# How long a §8.7 decline that answered 0x40 "transfer pending" may stay
# pending before another one is allowed.
#
# MEASURED 2026-11-16, two cashouts four minutes apart on one cabinet. The
# first decline completed in 0.84 s. The second took 7.05 s, and during it
# the cabinet re-raised 0x6A once a second -- each repeat drawing a fresh
# decline that the cabinet rejected with transfer status 0xC0, "not
# compatible with current transfer in progress" (Table 8.3e). Six futile
# LP 0x72 exchanges, spent in exactly the window where the channel matters.
#
# A decline already pending cannot be hurried by sending another; 0xC0 says
# so. The only reason to allow one at all is that an exception 0x69 which
# never arrives would otherwise wedge the decline off for the rest of the
# run -- so this is a stuck-state escape, not a retry interval.
AFT_DECLINE_PENDING_TIMEOUT_S = 12.0
DEFAULT_POOL_AGE_ALERT_HOURS = 36.0
# AGE IS NOT DEPTH, and the age alert cannot see this one.
#
# A pool can be old and full -- the lab on 2026-11-11, 243 hours stale with
# barely a cashout, alerting correctly and in no danger -- or young and
# nearly empty, which is a busy floor machine topped up an hour ago with
# 190 of its 200 numbers gone. The second is the one that bites and the
# age check says nothing about it, right up to the last number.
#
# When the pool empties the gateway has nothing to answer a 0x57 with, so
# every cashout becomes a handpay: below the printer limit, with every
# credit type printing correctly and the host answering in time. And it
# fails CORRELATED -- if the top-up stops, every gateway on the floor
# drains at once.
#
# A FIXED COUNT IS THE WRONG SHAPE for this, which is why 25 is now only a
# floor. 25 left out of 200 is six hours' warning on a busy cabinet; 25 left
# out of 30 is an alert that was already firing when the pool was full. The
# threshold has to scale with the pool, so the live one is
#
#     max(--pool-depth-alert, 20% of the pool size at the last fill)
#
# and --pool-depth-alert drops to 10: the floor that keeps a small pool from
# alerting at 2 or 3 numbers, where there is no time left to act. 20% binds
# above a pool of 50; the floor binds below it.
#
# "At the last fill", NOT the live available count. Twenty percent of a
# number that is itself shrinking is a threshold that runs away from the
# pool it is meant to measure -- it would never be crossed. pool_fills
# records the size, so the denominator stands still.
DEFAULT_POOL_DEPTH_ALERT = 10
POOL_LOW_WATER_FRACTION = 0.20

# SAS 6.02 §2.3.3 ("Polling Rate"): "The host may not issue general polls
# or long polls to any single gaming machine at a rate faster than once
# per 200 ms. The slowest allowable polling rate is 5000 ms." This is a
# protocol requirement, not a tuning knob -- it bounds --interval (see
# main()'s validation) and paces the immediate general-poll retries in
# _general_poll_with_retry() below, which would otherwise fire back-to-
# back with no delay between them.
SAS_MIN_POLL_INTERVAL_S = 0.2
SAS_MAX_POLL_INTERVAL_S = 5.0


@dataclass
class HistoryConfig:
    mode: str = "ring"  # "ring" or "append"
    cap: int = DEFAULT_HISTORY_CAP  # ring mode only; ignored in append mode
    # Seconds between history rows, in BOTH modes since 2026-11-19. 0 means
    # every cycle. None means "not asked for" and is resolved per mode in
    # __post_init__: every cycle for append, DEFAULT_HISTORY_INTERVAL for
    # ring -- what each did before the interval applied to append, so no
    # existing caller changes behaviour.
    interval: float | None = None
    burst_count: int = DEFAULT_BURST_COUNT

    def __post_init__(self) -> None:
        if self.mode not in ("ring", "append"):
            raise ValueError(f"mode must be 'ring' or 'append', got {self.mode!r}")
        if self.interval is None:
            self.interval = 0.0 if self.mode == "append" else DEFAULT_HISTORY_INTERVAL


@dataclass
class PollState:
    """Mutable state carried between poll_and_log() calls across one run."""

    last_meters: dict | None = None
    last_history_write: float | None = None  # None: never written yet, forces a write on the first cycle
    # Same shape, for the Table C-7 sweep: None forces one on the first
    # cycle, so a run always captures C-7 at least once however long it lives.
    last_c7_sweep: float | None = None
    # Same shape again, for the two sweeps that gained a cadence on
    # 2026-11-12. None forces one on the first cycle.
    last_full_sweep: float | None = None
    last_validation_sweep: float | None = None
    # TABLE C-7 CAPABILITY, decided by measurement rather than assumed.
    # None = still deciding, True = answers, False = does not and the
    # sweep is off for the rest of this run.
    c7_supported: bool | None = None
    # None = not yet judged, True = C-7 agreed with the full meter
    # sweep on real numbers, False = it disagreed. Reset at every
    # epoch, because the question is about THIS cabinet.
    c7_verified: bool | None = None
    c7_disagreements: int = 0
    # The epoch the verdict was reached in. open_epoch() has ten call
    # sites and a RAM clear does not use the same one as a machine swap,
    # so resetting at each of them would miss one -- it already did.
    # Comparing instead means any new epoch invalidates the verdict from
    # wherever it was opened.
    c7_verified_epoch: int | None = None
    # Pairs seen disagreeing and NOT yet seen agreeing. A pair is only
    # cleared by being compared again and matching -- a cycle that did
    # not read it proves nothing about it.
    c7_disagreeing: tuple = ()
    # The unproven validation pairings are reported ONCE per run, not every
    # cycle: they are a question for the operator's data, not an event, and
    # a question repeated every 12 seconds is noise that buries the answer.
    c7_observed_reported: bool = False
    # THE EIGHT SINGLE-METER PAIRS STAY ON THE BOOKS PAST THE VERDICT.
    # None until a verdict is reached, then the pairs not yet shown to
    # agree. Empty means every one of them has been. See
    # verify_c7_against_full_meters().
    c7_pairs_outstanding: tuple | None = None
    # A VERDICT REACHED ON ALL-ZERO METERS. See C7_PROVISIONAL_WATCH.
    # True means C-7 is in use on a cabinet where nothing has yet proved
    # it right -- only that nothing proves it wrong.
    c7_provisional: bool = False
    c7_provisional_baseline: dict | None = None
    # Said once, not once a cycle: a cabinet that never answers would
    # otherwise print this line every two seconds for ever.
    c7_link_wait_reported: bool = False
    # THE PLAY LOCKOUT WHILE THE C-7 QUESTION IS OPEN. See
    # c7_question_open() and C7_VERDICT_DISABLE_TIMEOUT_S.
    #
    # `gaming_disabled_at` is set ONLY when this gateway itself sent LP
    # 0x01, and LP 0x02 is sent ONLY when it is set. Still deliberate and
    # still a safety property -- but NOT for the reason this comment used
    # to give. It said a gateway enabling on a timer could clear an
    # ATTENDANT'S lockout and put a machine someone had taken out of
    # service back on the floor; the operator measured that on 2026-12-05
    # and it is false (LAB-PENDING 18). §7.4's "any other means" means
    # other HOST-side means.
    #
    # THE RULE SURVIVES ITS OWN JUSTIFICATION, which is why it is still
    # here: a gateway that sends LP 0x02 on a timer rather than on its
    # own record is enabling a machine it has no evidence it disabled --
    # another host, a technician's tool, a previous run with different
    # arguments. We only ever undo our own action, because it is the only
    # action we can know about.
    gaming_disabled_at: float | None = None
    gaming_disabled_epoch: int | None = None
    # A TUPLE, NOT AN INT OR NONE, and the reason is a bug this caught on
    # its first test. `epoch_id` is None when epoch bookkeeping FAILED --
    # "continuing to log into epoch None" is a real runtime path, printed
    # when the identity poll does not answer. With `None` meaning both
    # "no epoch known" and "gate not yet armed", `epoch_id !=
    # c7_gate_epoch` was None != None on exactly the cabinet whose
    # identity could not be read: the lockout silently never armed. An
    # unknown epoch is still a cycle where the C-7 question may be open.
    # () is a value no epoch can take, so the first cycle always arms.
    c7_gate_armed_for: tuple = ()
    # Exception 0x86, "gaming machine is out of service (by attendant)".
    # A SEPARATE CONDITION from this gateway's lockout, measured by the
    # operator 2026-12-05: our LP 0x02 does not clear it and it survives
    # a machine reboot. So it gates nothing in release_c7_play_lockout()
    # and is reported once; it does stop arm_c7_play_lockout() bothering
    # to disable a cabinet that is already out of play.
    attendant_out_of_service: bool = False
    attendant_state_reported: bool = False
    # When the 90s started counting: the first cycle that could reach a
    # verdict, NOT when LP 0x01 was sent. See release_c7_play_lockout().
    c7_verdict_clock_from: float | None = None
    c7_sweeps_done: int = 0
    c7_sweeps_with_data: int = 0
    c7_empty_streak: int = 0
    c7_first_sweep_at: float | None = None
    burst_remaining: int = 0
    # DRAIN PRIORITY. When the cabinet is producing events faster than the
    # sweep leaves room to collect, the optional meter polls are deferred
    # and the time is spent on general polls instead. See _should_drain().
    draining: bool = False
    drain_cycles: int = 0          # how many cycles this run spent draining
    # What inbound WfA pulls cost the event stream this run, in poll
    # slots. The number that decides whether on-demand pulls are
    # affordable on a busy floor -- reported, not assumed.
    wfa_polls_spent: int = 0
    last_event_rate: float = 0.0   # events/s measured over the last sweep
    last_capacity: float = 0.0     # polls/s §2.3.3 pacing allows
    # Continuity. epoch_id is the epoch every meter row written this cycle
    # belongs to; see "Continuity: epochs" above.
    epoch_id: int | None = None
    identity: dict | None = None
    cycles_since_identity: int = 0
    # SET BY A LINK RECOVERY, CONSUMED BY maintain_epoch() IN THE SAME CYCLE.
    #
    # Operator, 2026-11-16: "in real life technicians maybe won't even turn
    # anything off and they will plug the sas cable like nothing. That's why,
    # after a sas disconnect and reconnect, identity check must become a
    # standard. Without the need of waiting identity check cycle."
    #
    # The scheduled check is every IDENTITY_CHECK_CYCLES cycles -- four
    # minutes at the lab interval -- and a gap of DEFAULT_COMMS_GAP_SECONDS
    # or more already triggers a full interrogation. What fell between them
    # was the SHORT gap: a cable moved between two cabinets within reach of
    # each other, back on the wire in under thirty seconds, with every row
    # until the scheduled check filed under the previous cabinet's epoch.
    force_identity_check: bool = False
    force_identity_attempts: int = 0
    # Monotonic, set when a §8.7 decline answers 0x40 (transfer pending) and
    # cleared when exception 0x69 reports it complete. While it is set, a
    # further decline would be answered 0xC0 and achieve nothing.
    aft_decline_pending_since: float | None = None
    # Consecutive cycles whose general poll failed outright, and when the
    # first of them was. Together they are how long the link has been down,
    # which is the only thing that distinguishes a flaky byte from somebody
    # walking off with the cable.
    consecutive_poll_failures: int = 0
    gap_started_mono: float | None = None
    # A cabinet in a lockup answers general polls and refuses long polls.
    # See the REFUSING-NOT-DISCONNECTED block in the meter-failure path.
    general_poll_ok_this_cycle: bool = False
    refused_poll_streak: dict = field(default_factory=dict)
    refused_poll_reported: set = field(default_factory=set)
    # The last few general-poll bytes, and whether the framing fault they
    # can add up to has been reported. See note_general_poll_code().
    recent_poll_codes: list = field(default_factory=list)
    # (exception code, machine_events rowid) for the rows filed recently,
    # so the ones filed before a framing fault became detectable can be
    # retracted when it is. See _retract_misframed_events().
    recent_event_rows: list = field(default_factory=list)
    framing_fault_reported: bool = False
    # Said once per run, not once per poll: a cabinet in RTE answers every
    # general poll with its address, and LP 0x0E either takes or it does not.
    rte_recovery_attempted: bool = False
    # THE MID-RUN ESCAPE. The dispatch only ASKS for it: it sets
    # rte_escape_wanted and the poll cycle does the three polls, because
    # _dispatch_exception() is the one function every exception passes
    # through and the one that must never raise. A lock/poll/release
    # sequence does not belong in it. See RTE_MIDRUN_ESCAPE_COOLDOWN_S.
    rte_escape_wanted: bool = False
    rte_escape_failures: int = 0
    rte_escape_last_mono: float | None = None
    rte_escape_exhausted_reported: bool = False
    # A positive C-7 verdict earned before the identity poll answered, as
    # (earned_at, detail). See remember_c7_verdict() and flush_c7_verdict().
    c7_verdict_unstored: tuple | None = None
    multibyte_link_reported: bool = False
    interrogation_pending: float | None = None  # gap seconds, once recovered
    # --rte was asked for, and whether the machine has actually been put into
    # it. They are not the same thing, and the gap between them is where a
    # whole soak went: see poll_and_log()'s retry.
    rte_wanted: bool = False
    rte_enabled: bool = False
    # The pool-age alert is one CONDITION, not one event per cycle. These
    # track the episode so poll_errors gets a record of it rather than a flood
    # -- see _check_pool_age().
    # Exception 0x3C seen; the re-read is deferred like the comms-restored
    # interrogation, for the same reason -- see poll_and_log().
    options_change_pending: str | None = None
    # Off unless --decline-aft-cashout is passed. §8.7's stage 1 costs ~8s
    # on every cashout when nothing answers it; declining skips straight to
    # the ticket path. Per-model: on a cabinet with no printer "its own
    # means" is an attendant, so this would make things worse there.
    decline_aft_cashout: bool = False
    # §12.5.3's coin-in meter, from the last game-start event seen. The
    # live continuity check compares each new one against it.
    last_game_start_coin_in: int | None = None
    last_game_start_at: str | None = None
    stream_gaps: int = 0
    stream_credits_lost: int = 0
    # Headroom: events collected and the window they arrived in.
    events_this_cycle: int = 0
    # THE WINDOW THOSE EVENTS ARRIVED IN. monotonic, set where the counters
    # above are zeroed -- which is the ONLY place they are zeroed, so this
    # stays matched to the numerator even across the failure paths that
    # return early without resetting.
    #
    # WHY THIS FIELD EXISTS. The rate was events_this_cycle divided by
    # `meter_poll_elapsed`, the SWEEP's duration. Those are different
    # windows, and not by a little:
    #
    #   * events_this_cycle is incremented in _dispatch_exception, which
    #     runs at the cycle-top general poll (BEFORE the sweep starts) and
    #     inside _drain_sleep (AFTER the cycle has reported and reset).
    #     Its window is the whole cycle, reset to reset.
    #   * meter_poll_elapsed is monotonic_fn() - mono_now, and mono_now is
    #     taken after the cycle-top poll. Its window is the sweep alone.
    #
    # So a short sweep divided a cycle's worth of events by a fraction of
    # the cycle. MEASURED on the operator's 2026-11-26 19:51-19:55 run,
    # 74 cycles decoded from the printed rate and sweep (the numerator is
    # recoverable exactly -- largest residual off an integer, 0.03):
    #
    #   steady play   2 events / 0.622 s sweep = 3.22/s reported
    #                 2 events / 2.66  s cycle = 0.75/s true      4.3x
    #   burst       153 events / 1.154 s sweep = 132.61/s reported
    #               153 events / 23.92 s cycle = 6.39/s true     20.7x
    #
    # AND THE INFLATION IS LARGEST EXACTLY WHEN THE DEFENCE IS WORKING,
    # because drain priority is what shortens the sweep (22 long polls to
    # 8, 9.06 s to 0.62 s). The defence inflated the number deciding
    # whether the defence stayed engaged.
    #
    # WHAT IT COST. _should_drain() leaves at DRAIN_LEAVE_FRACTION of the
    # baseline budget. Over 142.6 s of ordinary single-game-per-cycle play
    # (54 cycles, 63 games, 128 events) the reported mean was 3.62/s = 72%
    # of the 5.0/s budget, so drain priority LATCHED; the true mean was
    # 0.90/s = 18%, below the 30% leave fraction, so it should have
    # released. It stayed on for 3 m 46 s and let go only when play
    # stopped entirely (0.00 ev/s, 19:55:01).
    #
    # A latch is not what this defence is. Drain priority abandons the
    # optional sweep AND pins the poller to 40 ms (SAS_FAST_POLL_INTERVAL_S);
    # held indefinitely on a machine that is simply being played, that is
    # continuous 40 ms polling with Table C-7 and the full meter sweep
    # permanently stale: a conditional defence degraded into unconditional
    # fast polling, which is the one thing this design is meant not to do.
    #
    # Simulating the corrected rates back through the UNCHANGED 50%/30%
    # dead band over that same run: 3 transitions, drain priority on for 7
    # of 73 cycles, engaging one cycle BEFORE the 153-event burst and
    # releasing when it ended. No flapping, so no new hysteresis is needed
    # -- the fractions were never the problem. HANDOVER §15q.
    events_window_mono: float = 0.0
    # SEEN, not filed. events_this_cycle is incremented in
    # _dispatch_exception, and the heartbeat QUEUES most codes into `seen`
    # to dispatch after the sweep -- so mid-sweep that counter is still
    # near zero however hard the cabinet is flooding. The live drain probe
    # read it anyway and therefore could never fire, which is why
    # --drain-priority did nothing on its first burst (2026-11-09T00:18).
    events_seen_live: int = 0
    # EVENTS THE HEARTBEAT NEVER SEES, because they arrived as §12.3
    # pre-emptions of a long poll instead of between polls. Counted
    # separately and added to events_seen_live by the drain probe.
    #
    # MEASURED 2026-11-16: a button burst pre-empted one Table C-7 chunk 24
    # times over 24.033 s. Every reissue carried a real event away, and not
    # one of them reached events_seen_live -- so the probe computed
    # 0.00 events/s and declined to fire, 24 times in a row. Drain priority
    # engaged only when the poll finally exhausted max_requeue and raised
    # SASPreempted.
    #
    # This is HANDOVER §14h's bug 1 one layer down: the probe went blind in
    # exactly the conditions it exists to detect, because the busier the
    # channel the more events arrive as pre-emptions rather than through
    # the heartbeat.
    preempted_events_live: int = 0
    # LOSS THAT ACTUALLY HAPPENED, this cycle. Two independent witnesses:
    # the cabinet's own 0x70, and §12.5.3's arithmetic on the coin-in
    # carried inside each game start. Neither is a model of the queue --
    # both are evidence that something is already gone.
    overflows_this_cycle: int = 0
    gaps_this_cycle: int = 0
    # FAST POLLING UNDER PRESSURE. None until the machine has been asked;
    # True only if LP 0xA0 Table 7.14e bit 0 says it supports 40 ms. Never
    # assumed: a cabinet that does not advertise it never gets polled fast,
    # whatever the flags say.
    fast_poll_supported: bool | None = None
    normal_poll_interval: float = 0.0   # what to restore when drain ends
    # THE DECISION MUST NOT MOVE WHEN THE RATE MOVES.
    #
    # last_capacity is 1/current interval, so switching to 40 ms multiplies
    # it by 7.5 -- and the SAME event rate then reads as a seventh of the
    # budget and drain mode turns straight back off, which restores 300 ms,
    # which makes it look busy again. Measured 2026-11-09T18:46: ON at 3.3
    # ev/s "against a 3.3/s budget", OFF two seconds later at 2.59 "against
    # a 25.0/s budget", repeatedly. The hysteresis cannot help: it guards
    # the numerator and this moves the DENOMINATOR.
    #
    # So the decision uses the BASELINE budget -- what the configured
    # interval could collect -- which does not change when we temporarily
    # speed up. The question is "is the cabinet out-running our normal
    # rate", and the answer must not depend on our answer to it.
    baseline_capacity: float = 0.0
    fast_poll_active: bool = False
    # HOW MANY SWEEPS THIS DRAIN EPISODE COST, reported on the OFF line.
    # Reset when drain priority turns ON, so the figure belongs to one
    # burst rather than to the life of the process. See
    # _MeterSweepAbandoned and his ruling of 2026-12-05.
    drain_sweeps_abandoned: int = 0
    fast_poll_fallback_announced: bool = False
    pool_stale_since: str | None = None
    pool_low_since: str | None = None
    pool_stale_last_row: float | None = None
    pool_stale_last_print: float | None = None
    clear_candidate_cycles: int = 0
    clear_first_seen_at: str | None = None
    # THE ONLY ticket-in path there is (§9). With --server-ticket-authority
    # the poller asks the SERVER what an escrowed ticket is worth, through
    # validation_queries and the gateway client, and holds no authority of
    # its own. Without it the poller records the insertion and answers
    # nothing, and the cabinet hands the ticket back on its own §15.12
    # timeout.
    #
    # There used to be a second path: --lab-ticket-authority answered from a
    # JSON file on the gateway. It was removed on 2026-11-15, on the
    # operator's instruction, once the server round trip was proven on
    # hardware -- see MIGRATION-SPEC-AMENDMENTS A27. A gateway that decides
    # what a ticket is worth can pay a ticket the cage already paid, and
    # nothing on the gateway can know that.
    server_ticket_authority: bool = False
    ticket_query_timeout_s: float = 2.0
    ticket_query_backoff_s: float = 30.0
    ticket_query_cap: int = 10
    ticket_query_cap_window_s: float = 60.0
    # Monotonic. None means "not backing off".
    ticket_query_backoff_until: float | None = None
    ticket_query_times: list | None = None
    # Set by the handpay detection below and read by nothing that acts on
    # it any more: --lab-auto-handpay-reset was removed with the lab ticket
    # authority on 2026-11-15. Kept because the AGE of a lockup is reported.
    #
    # handpay_pending_since is monotonic, not wall clock: it is measuring how
    # long a lockup has gone unattended, and a clock that can step backwards
    # over NTP would make that negative.
    handpay_pending_since: float | None = None
    handpay_resets: int = 0
    aft_pushes: int = 0
    aft_cents_pushed: int = 0
    aft_last_push_mono: float | None = None
    # The meters as they stood BEFORE the first zeroed reading. Confirmation
    # has to compare against this, not against the previous cycle: once the
    # first zero is in, last_meters is zero too, nothing can "fall to zero"
    # again, and a check against the previous cycle would decide the meters
    # had recovered on the very next poll.
    clear_baseline: dict | None = None
    # Set when the machine itself announces a meter reset (CLEAR_ANNOUNCED_BY).
    # Consumed by the next maintain_epoch() call, which needs no further
    # evidence: the machine has already said so.
    clear_announced_at: str | None = None

    def count_preempted_event(self) -> None:
        """One §12.3 pre-emption just took an event out of the heartbeat.

        Passed into _poll_all_meters() as ``on_preempted`` so the live
        drain probe can see events that never reach events_seen_live.
        A method rather than a closure over ``state`` because the sweep
        function has no state to close over -- that mistake shipped on
        2026-11-16 and crashed the poller on its first optional poll.
        """
        self.preempted_events_live += 1


# --- Continuity: epochs -----------------------------------------------------
#
# A gateway on a floor does not stay pointed at one unchanging machine. The
# two events that break a meter history are both routine:
#
#   RAM CLEAR -- on EGT especially, a progressive change or a game package
#   change requires one, and every meter goes to zero. It is scheduled
#   maintenance, not a fault.
#
#   MACHINE SWAP -- the gateway is moved to a different cabinet, which needs
#   new HMAC keys and has an entirely unrelated meter history.
#
# Neither may stop the poller. A technician on a floor has no screen and no
# keyboard, and a gateway that needs attention after every RAM clear is a
# gateway that generates callouts. So the poller records the discontinuity and
# keeps going; resolving it is the CMS's job, which is where the history to
# resolve it with lives.
#
# Silence would be worse than stopping, though. Writing post-clear meters into
# the same history as pre-clear ones produces a record that looks continuous
# and is not -- every total computed across the boundary is wrong, and nothing
# says so. Hence epochs: each row of meter history belongs to one, and a new
# epoch is an explicit, queryable statement that nothing before it reconciles
# against anything after it.
#
# acknowledged_at is for the CMS and the gateway never sets it, so
# "SELECT * FROM machine_epochs WHERE acknowledged_at IS NULL" is the
# complete list of discontinuities nobody has dealt with yet.

# How many consecutive cycles must agree before a mass-zero reading is called
# a RAM clear. A single sweep can come back wrong -- a cable nudged, a machine
# mid-reset, a decode fault -- and declaring an epoch on one bad read would
# fabricate a discontinuity that never happened, which is the same corruption
# this exists to prevent, just in the other direction. Three cycles of the
# same answer is cheap; the meters are not going anywhere.
CLEAR_CONFIRM_CYCLES = 3

# Exceptions by which a machine announces, in SAS's own words, that its meters
# are gone. Captured on an EGT Premier during a technician's RAM clear:
#
#   0x7A  gaming machine soft (lifetime-to-date) meters reset to zero
#   0x32  CMOS RAM error (no data recovered from EEPROM)
#   0x3A  memory error reset (operator used self test switch)
#
# This beats inferring a clear from the meters. The meter heuristic reads a
# consequence and needs three cycles to be sure; 0x7A is the machine stating
# the fact, and one of them is worth more than any amount of the other. The
# heuristic stays as the backstop for the case no exception can cover -- a
# clear performed while the gateway was not running, where the queue has long
# since been drained by someone else or the event predates this database.
#
# 0x7B (bill validator period totals reset) is deliberately NOT here: an
# attendant resets those during a normal drop, with the lifetime meters
# untouched, so treating it as a clear would open an epoch on every drop.
CLEAR_ANNOUNCED_BY = {0x7A, 0x32, 0x3A}

# A mass-zero is this fraction of the cumulative meters that previously held a
# non-zero value. Not all of them: a machine can legitimately report a few
# meters it no longer populates, and demanding 100% would miss real clears.
CLEAR_FRACTION = 0.8

# Identity is 2-3 extra long polls, so it is not read every cycle. It IS read
# whenever the meters look cleared, because that is the one moment it matters:
# a RAM clear and a machine swap look identical in the meters and are told
# apart only by who is answering.
IDENTITY_CHECK_CYCLES = 120


# How long a second writer waits for the poller's write lock before giving up.
# The poller's own cycle is 5-7s at 300ms pacing, so anything near SQLite's
# default (and Python's 5s) loses the race on a busy gateway. §5.4's "replace
# the pool without restarting anything" is only true if the replacement is
# willing to wait out one cycle.
GATEWAY_DB_BUSY_TIMEOUT_MS = 30_000


def open_gateway_db(path: str, *, busy_timeout_ms: int = GATEWAY_DB_BUSY_TIMEOUT_MS):
    """Open the gateway database the way every writer to it must.

    TWO PRAGMAS, AND BOTH WERE MISSING. Three documents in this repository
    asserted "SQLite is in WAL mode, so a second writer is fine"; nothing
    anywhere ever set it. The database was in the default rollback-journal
    mode, where a writer takes an EXCLUSIVE lock that blocks readers too --
    the opposite of what the claim promised, and nobody had run the two tools
    against each other to find out.

    It surfaced as `sqlite3.OperationalError: database is locked` from
    pool_replace.py's BEGIN IMMEDIATE while a soak was running, i.e. in
    exactly the live-replacement case §5.4 describes a CMS performing.

    journal_mode is persistent: set once, it stays in the file. busy_timeout
    is per-connection and must be set by every process that writes.

    AND A THIRD, WHOSE ORDER IS LOAD-BEARING. auto_vacuum can only be
    changed on a database that is still NEW -- no table created yet -- or
    by running a full VACUUM, which takes the write lock for as long as it
    takes to rewrite the file. On a gateway that is §15.7's ten seconds
    gone and a cashout turned into a handpay, so a database that was not
    created in INCREMENTAL mode can never be converted while the poller
    runs. Setting it HERE means no gateway ever needs that conversion.

    It must be set BEFORE journal_mode, and this is not style. Switching to
    WAL writes the database header, after which the file is no longer new
    and `PRAGMA auto_vacuum` is accepted, silently ignored, and reads back
    as NONE. MEASURED, both orders, on sqlite 3.45.1:

        auto_vacuum then WAL  ->  auto_vacuum = 2 (INCREMENTAL)
        WAL then auto_vacuum  ->  auto_vacuum = 0 (NONE), no error

    AND A FOURTH, WHICH IS A DEFAULT WRITTEN DOWN ON PURPOSE (2026-12-09).
    `synchronous = FULL` is already SQLite's default, so this line changes
    nothing today. It is here because the operator's ruling of 2026-12-09
    made a POWER CYCLE of the gateway a designed remedy -- the server may
    ask for one, at most once per gateway per two hours -- rather than an
    accident that happens occasionally.

    In WAL mode, FULL fsyncs the write-ahead log on every commit, so a
    power cut loses no committed transaction. `synchronous = NORMAL` is
    the standard WAL speed-up and is widely recommended; it syncs only at
    checkpoints, and under it a power cycle silently loses the last
    commits -- which on this database is undrained money, a handpay nobody
    filed, a ticket whose outcome is now unknown. No corruption either
    way; durability is the whole difference.

    So it is SET, not inherited. The first paragraph of this docstring is
    what an unstated pragma assumption costs: three documents asserted WAL
    and nothing set it. A future edit that wants NORMAL for speed has to
    delete a line that says why not.

    A database that already has tables is left exactly as it is. This
    function never runs a VACUUM: doing that on open would put the lock
    at poller startup, which is the one moment a gateway cannot afford it.
    `examples/db_maintain.py enable-auto-vacuum` converts an existing file,
    deliberately, with the poller stopped.
    """
    conn = sqlite3.connect(path, timeout=busy_timeout_ms / 1000)
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
    conn.execute("PRAGMA journal_mode = WAL")
    # Stated, not inherited: a power cycle is now a remedy the server may
    # ask for, so losing the last commits is losing money nobody filed.
    conn.execute("PRAGMA synchronous = FULL")
    return conn


def read_identity(client) -> dict:
    """Who is answering. Every field is optional -- section 4.4 lets a machine
    ignore a long poll it does not support, and an unreadable identity is not
    evidence that the machine changed.
    """
    identity: dict = {"serial_number": None, "asset_number": None,
                      "sas_version": None}
    try:
        version = client.send_sas_version_and_serial()
        identity["serial_number"] = version.serial_number.strip()
        identity["sas_version"] = version.sas_version.strip()
    except SASError:
        pass
    try:
        identity["asset_number"] = client.aft_game_lock_and_status_request(
            lock_code=0xFF).asset_number
    except SASError:
        pass
    return identity




# Imported, never copied: two placeholder lists drift, and the floor lessons
# that built this one (an empty serial, all zeros, "n/a", and an IGT cabinet
# reporting asset 7 with serial "7") were paid for once already in
# survey_store.py, so the sibling directory is on the path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from saspy.constants import (  # noqa: E402
    HOSTNAME_PREFIX,
    gateway_hostname,
    is_placeholder_identifier,
)


# Table A-1 defines exception 0x00 ("no activity") and then jumps to 0x11, so
# 0x01-0x10 are entirely unassigned. A general poll answering with one of those
# AND with this client's own address is unambiguously the Table 12.5 address
# byte being read as an exception code -- real time event mode left enabled in
# the cabinet by an unclean stop.
#
# The detection only holds for addresses 1-16. At address 20 a returned 0x14
# is both the address and a real code ("reel 1 ... "), and nothing can tell
# them apart from one byte; this project's cabinets are on address 1.
RTE_STUCK_DETECTABLE_BELOW = 0x11

# THE MID-RUN ESCAPE'S BOUNDS. LAB-PENDING 19's last open tail: a cabinet
# that enters real time event mode MID-RUN waited for somebody to restart
# the poller, because the startup escape is the only one that existed.
#
# The cure is the same brief lockout the operator ruled on for startup --
# "The lockup will be momentarily; so it doesn't hurt anything" -- but
# mid-run it needs bounds that startup does not, for one reason: startup
# happens once and the poll loop happens fifteen times a minute. An
# unbounded escape on a cabinet that will not leave the mode is a machine
# disabled every cycle for no gain, which is the opposite of the point.
#
# FIVE MINUTES between attempts, and THREE attempts, after which the
# cabinet needs a power cycle and this gateway says so and stops trying.
# Three because that is already the number the startup escalation uses
# (RTE_STUCK_STARTS_BEFORE_ALERT) and one scale is easier to reason about
# than two; five minutes because the thing being waited for is a human,
# not a retry.
RTE_MIDRUN_ESCAPE_COOLDOWN_S = 300.0
RTE_MIDRUN_ESCAPE_MAX = 3


def rte_looks_stuck(code: int, address: int) -> bool:
    """Whether one general-poll byte says the cabinet is still in RTE."""
    return (int(code) == int(address)
            and 0 < int(address) < RTE_STUCK_DETECTABLE_BELOW)


# A BURST OF UNASSIGNED CODES IS A FRAMING FAULT, NOT A STREAM OF EVENTS.
#
# MEASURED 2026-11-30, on a cold boot of a gateway with no earth bond. Sixty
# bytes were filed into machine_events as real cabinet events. The complete
# set of distinct values, in binary:
#
#     0x01  00000001     0 leading ones
#     0x81  10000001     1
#     0xC1  11000001     2
#     0xE0  11100000     3
#     0xF0  11110000     4
#     0xF8  11111000     5
#     0xFC  11111100     6
#     0xFE  11111110     7
#     0xFF  11111111     8
#
# Nine values, each with exactly one more leading 1 bit than the last, and
# eight of the nine UNASSIGNED in Table A-1. RS-485 idles at mark (logical
# 1), so this is one UART triggering on an edge and sampling an undriven
# pair -- a single artefact, not nine events.
#
# WHY IT MATTERS MORE THAN A WRONG LOG LINE. machine_events drains to the
# CMS. 0x81 is assigned ("hopper level low detected") and was filed
# SEVENTEEN TIMES against a ticket-only cabinet that has no hopper, so the
# server was told something false about a machine, from a link that could
# not carry a single long poll. That is the wrong-player-data failure this
# project exists to remove, arriving through our own front door.
#
# WHY THE DETECTOR TRIGGERS ON "UNASSIGNED" AND NOT ON THE BIT PATTERN.
# A rule shaped like the staircase would be fitted to one night's noise;
# plenty of legitimate codes have the same few bit transitions. Unassigned
# codes, by contrast, are the one thing a conforming cabinet never sends:
# Table A-1 defines 0x00 and then 0x11 upward, so anything it does not list
# is either a misread byte or a vendor extension this gateway must not
# invent meaning for. Counting those is enough to catch the artefact, and
# the QUARANTINE then covers the assigned values caught up in it -- which is
# how the seventeen 0x81s get stopped without writing 0x81 into a rule.
#
# A WINDOW, NOT A STREAK. The burst interleaved assigned and unassigned
# values, so a consecutive-run counter would have been broken by every
# 0x81 and never fired.
FRAMING_FAULT_WINDOW = 8
UNASSIGNED_CODES_BEFORE_FRAMING_FAULT = 3


def code_is_assigned(code: int) -> bool:
    """Does Table A-1 define this general-poll exception code at all?"""
    return int(code) in GENERAL_POLL_EXCEPTIONS


def note_general_poll_code(state, code: int) -> bool:
    """Record one general-poll byte; return True while the byte stream must
    be treated as a framing fault rather than a stream of events.

    Once this returns True the caller must neither FILE the code nor ACT on
    it. Dropping a real event that happens to fall inside the window is the
    deliberate trade: on a link this broken the event was never readable,
    and the operator's own rule applies -- "i prefer false refusal than
    falsely accepting an outcome unknown". A gateway that acts on a misread
    byte can reset a handpay or stamp a ticket on the strength of noise.

    Also deliberately does NOT touch the event rate or the drain decision.
    The 2026-11-30 burst tripped drain priority and changed the poll rate,
    which is a second-order symptom of the same fault; the fix is to stop
    feeding drain priority garbage, not to change how it weighs what it is
    given.
    """
    window = state.recent_poll_codes
    window.append(int(code))
    del window[:-FRAMING_FAULT_WINDOW]
    unassigned = sum(1 for c in window if not code_is_assigned(c))
    if unassigned >= UNASSIGNED_CODES_BEFORE_FRAMING_FAULT:
        return True
    # Clear only on a window with NOTHING unassigned in it. A single good
    # byte among the noise is not a recovery.
    if unassigned == 0:
        state.framing_fault_reported = False
    return False


def _retract_misframed_events(conn, state) -> tuple[int, int]:
    """Delete the machine_events rows filed before the framing fault became
    detectable. Returns (retracted, already drained to the server).

    WHY THIS IS NECESSARY AND NOT FUSSY. A framing fault cannot be seen
    from its first byte -- the pattern does not exist yet -- so by the time
    note_general_poll_code() can say so, UNASSIGNED_CODES_BEFORE_FRAMING_
    FAULT bytes have already been filed. On 2026-11-30 the second byte of
    the burst was 0x81, which decodes to a real hopper fault. Stopping the
    other sixteen and keeping that one would still be telling the server
    something false about a ticket-only cabinet.

    Scoped to codes still inside the detector's window, so a genuine event
    from before the burst is not swept up with it. A real event that falls
    INSIDE the window is retracted, deliberately: on a link this misframed
    its bytes are not trustworthy either, and that is the same call the
    quarantine itself makes.

    Rows the drain has already sent carry synced_at, and deleting them here
    would not unsay anything -- the server has them. They are counted and
    reported instead, because an operator needs to know the CMS holds rows
    this gateway has since disowned.
    """
    if conn is None or not state.recent_event_rows:
        return (0, 0)
    suspect = set(state.recent_poll_codes)
    ids = [rowid for code, rowid in state.recent_event_rows if code in suspect]
    if not ids:
        return (0, 0)
    marks = ",".join("?" * len(ids))
    try:
        drained = conn.execute(
            f"SELECT COUNT(*) FROM machine_events WHERE id IN ({marks}) "
            "AND synced_at IS NOT NULL", ids).fetchone()[0]
        cur = conn.execute(
            f"DELETE FROM machine_events WHERE id IN ({marks}) "
            "AND synced_at IS NULL", ids)
        retracted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    except sqlite3.Error:
        return (0, 0)
    state.recent_event_rows = [
        (code, rowid) for code, rowid in state.recent_event_rows
        if rowid not in set(ids)]
    # The headroom numerator must lose them too, or drain priority still
    # weighs events this gateway has disowned.
    state.events_this_cycle = max(0, state.events_this_cycle - retracted)
    return (retracted, drained)


# HOW MANY CONSECUTIVE STARTS MAY FIND THE FRAMING STUCK BEFORE IT IS
# SOMEBODY'S PROBLEM RATHER THAN THE GATEWAY'S.
#
# Operator's own framing of it, LAB-PENDING 19: "Two is a coincidence;
# three is a cabinet that will not recover on its own."
#
# Two is genuinely a coincidence: an unclean stop leaves the mode on, the
# next start clears it, and a second unclean stop in the same session is
# an ordinary evening in a lab. Three consecutive starts that CANNOT
# clear it is a cabinet whose event flood is winning, and no number of
# further restarts changes that -- only stopping play, or a power cycle,
# which Section 12 guarantees clears the mode.
RTE_STUCK_STARTS_BEFORE_ALERT = 3


def read_rte_framing(conn) -> tuple[int, str | None, str | None]:
    """(consecutive stuck starts, when the run began, when it escalated)."""
    if conn is None:
        return (0, None, None)
    try:
        row = conn.execute(
            "SELECT consecutive_stuck, first_stuck_at, escalated_at "
            "FROM rte_framing WHERE id = 1").fetchone()
    except sqlite3.Error:
        return (0, None, None)
    return (int(row[0]), row[1], row[2]) if row else (0, None, None)


def migrate_rte_framing_escape_columns(conn: sqlite3.Connection) -> None:
    """Give an existing `rte_framing` the escape columns and `synced_at`.

    `CREATE TABLE IF NOT EXISTS` is a no-op on a table that already
    exists, so a gateway that has been running keeps the old six columns
    and every statement naming the new ones fails. Item 22 is the lesson
    this is written against: a silent `except sqlite3.Error` hid a schema
    change that never happened, and the feature quietly did nothing.

    SO THIS IS LOUD AND IT DOES NOT SWALLOW. Each added column prints,
    and a failure raises rather than leaving a half-migrated table behind
    a reassuring silence.

    `synced_at` is the one that matters most: without it the row never
    drains, the server never learns the gateway gave up, and his reboot
    step cannot exist. Existing rows get NULL, which reads as "never
    sent" -- correct, because they never were.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(rte_framing)")}
    if not columns:
        return                      # a fresh database: the DDL built it
    for name, decl in (("escape_attempts", "INTEGER NOT NULL DEFAULT 0"),
                       ("exhausted_at", "TEXT"),
                       ("recovered_at", "TEXT"),
                       ("recovered_by", "TEXT"),
                       ("recoveries", "INTEGER NOT NULL DEFAULT 0"),
                       ("self_restart_at", "TEXT"),
                       ("self_restart_failed_at", "TEXT"),
                       ("synced_at", "TEXT")):
        if name in columns:
            continue
        conn.execute(f"ALTER TABLE rte_framing ADD COLUMN {name} {decl}")
        print(f"migrated: added {name} to rte_framing"
              + ("  -- the row now DRAINS, so the server can see a stuck "
                 "cabinet" if name == "synced_at" else ""))


def read_rte_escape_state(conn) -> dict:
    """The mid-run escape's durable state, or an empty dict.

    SEPARATE FROM read_rte_framing(), which returns a three-tuple that
    four call sites and its own tests unpack positionally. Widening that
    to carry six more fields would be a change to every caller for the
    benefit of one.
    """
    if conn is None:
        return {}
    try:
        row = conn.execute(
            "SELECT escape_attempts, exhausted_at, recovered_at, "
            "recovered_by, recoveries, epoch_id, self_restart_at, "
            "escalated_at, self_restart_failed_at "
            "FROM rte_framing WHERE id = 1").fetchone()
    except sqlite3.Error:
        return {}
    if not row:
        return {}
    return {"escape_attempts": row[0] or 0, "exhausted_at": row[1],
            "recovered_at": row[2], "recovered_by": row[3],
            "recoveries": row[4] or 0, "epoch_id": row[5],
            "self_restart_at": row[6], "escalated_at": row[7],
            "self_restart_failed_at": row[8]}


def _current_epoch(conn) -> int | None:
    try:
        row = conn.execute(
            "SELECT id FROM machine_epochs WHERE ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def record_rte_escape_attempt(conn, now: str, failed: bool) -> int:
    """Count one brief lockout. Returns the attempts so far.

    THE COUNT IS ON DISK FOR THE SAME REASON THE STUCK COUNT IS: the
    thing being counted outlives the process. A reboot -- which is what
    the server tries next -- resets every in-memory counter, and a
    gateway that forgot it had already spent three lockouts would spend
    three more.
    """
    if conn is None:
        return 0
    epoch = _current_epoch(conn)
    conn.execute(
        "INSERT INTO rte_framing (id, escape_attempts, last_stuck_at, "
        "epoch_id, synced_at) VALUES (1, ?, ?, ?, NULL) "
        "ON CONFLICT (id) DO UPDATE SET "
        # A SWAPPED CABINET DOES NOT INHERIT THE OLD ONE'S ATTEMPTS.
        "escape_attempts = CASE WHEN rte_framing.epoch_id "
        "IS NOT excluded.epoch_id THEN ? "
        "ELSE rte_framing.escape_attempts + ? END, "
        "exhausted_at = CASE WHEN rte_framing.epoch_id "
        "IS NOT excluded.epoch_id THEN NULL "
        "ELSE rte_framing.exhausted_at END, "
        # AND THE ESCALATION LATCH. `record_rte_framing_stuck` clears this
        # on an epoch change and this writer did not, which did not matter
        # while the flag only suppressed a repeated alert. IT MATTERS NOW:
        # the operator ruled on 2026-12-09 that `escalated_at` makes the
        # server's ladder ENTER AT THE REBOOT RUNG. A swapped cabinet that
        # goes stuck mid-run before any start-up write would inherit the
        # previous cabinet's latch and be sent straight to a reboot,
        # skipping the restart it has never once been given. MEASURED
        # before fixing: epoch 2's first mid-run attempt read back
        # cabinet A's `escalated_at`.
        "escalated_at = CASE WHEN rte_framing.epoch_id "
        "IS NOT excluded.epoch_id THEN NULL "
        "ELSE rte_framing.escalated_at END, "
        # AND THE RECOVERY FIELDS, for the same reason as in
        # record_rte_framing_ok: on a mid-run episode this is the first
        # write under the new epoch, so it is where the old cabinet's
        # recovery has to stop being read as this one's.
        "recovered_at = CASE WHEN rte_framing.epoch_id "
        "IS NOT excluded.epoch_id THEN NULL "
        "ELSE rte_framing.recovered_at END, "
        "recovered_by = CASE WHEN rte_framing.epoch_id "
        "IS NOT excluded.epoch_id THEN NULL "
        "ELSE rte_framing.recovered_by END, "
        "recoveries = CASE WHEN rte_framing.epoch_id "
        "IS NOT excluded.epoch_id THEN 0 "
        "ELSE rte_framing.recoveries END, "
        # A SWAPPED CABINET HAS NOT SPENT THIS GATEWAY'S RESTART. Leaving
        # it would deny a fresh cabinet the free remedy on the strength of
        # its predecessor's record -- the same fault as the escalation
        # latch, which this writer also used to inherit.
        "self_restart_at = CASE WHEN rte_framing.epoch_id "
        "IS NOT excluded.epoch_id THEN NULL "
        "ELSE rte_framing.self_restart_at END, "
        "self_restart_failed_at = CASE WHEN rte_framing.epoch_id "
        "IS NOT excluded.epoch_id THEN NULL "
        "ELSE rte_framing.self_restart_failed_at END, "
        "last_stuck_at = excluded.last_stuck_at, "
        "epoch_id = excluded.epoch_id, synced_at = NULL",
        (1 if failed else 0, now, epoch, 1 if failed else 0,
         1 if failed else 0))
    _safe_commit(conn, now)
    state = read_rte_escape_state(conn)
    return int(state.get("escape_attempts") or 0)


def record_rte_escape_exhausted(conn, now: str, *,
                                asking: bool = False) -> None:
    """The gateway has given up. THIS IS THE SERVER'S CUE TO REBOOT IT.

    `asking` records, IN THE SAME COMMIT, that the gateway is about to ask
    for its own service restart. See the note in the body: split across
    two commits, the server could read "it could not restart itself" off a
    gateway that was about to.

    His sequence, 2026-12-09: the gateway tries, then the SERVER tries a
    remote reboot, and only if that does not resolve it is a person told.
    This row is the only thing that tells the server the first step is
    spent -- and it reaches the server because of `synced_at`.
    """
    if conn is None:
        return
    # BOTH FACTS IN ONE COMMIT WHEN THE GATEWAY IS ABOUT TO ASK, and that
    # is the other agent's catch of 2026-12-09, not a tidy-up.
    #
    # These were two commits with a `_safe_commit` between them, and the
    # CLIENT drains on its own cadence. Landing in that gap it shipped a
    # row saying `exhausted_at` set, `self_restart_at` NULL -- which is
    # exactly the state that MEANS "this gateway could not restart
    # itself", read by a server about to move to the power cycle. About a
    # gateway that was a millisecond from asking.
    #
    # I had told them to read that pair instead of waiting out a clock.
    # The advice was right and my own write order made it unsafe, which is
    # the same race I had warned THEM about on `escalated_at` the hour
    # before.
    conn.execute(
        "UPDATE rte_framing SET exhausted_at = COALESCE(exhausted_at, ?1), "
        "self_restart_at = CASE WHEN ?2 = 1 "
        "THEN COALESCE(self_restart_at, ?1) "
        "ELSE self_restart_at END, "
        "synced_at = NULL WHERE id = 1", (now, 1 if asking else 0))
    _safe_commit(conn, now)


# The file the ROOT helper watches. The poller is unprivileged and cannot
# restart a service; `deploy/nimasas-release-apply.path` watches this file
# and starts `deploy/nimasas-release-apply.service`, which runs as root and
# already handles `{"action": "restart", "services": [...]}`. The gateway
# client asks the same way for a restart the SERVER ordered, and
# `HOSTNAME_REQUEST` in this file is the same pattern again.
RESTART_REQUEST = Path("/var/lib/nimasas/poller/updates/request.json")

# Whether the "installer is busy" line has been said this run. The ask is
# retried every cycle while the rung is unspent, and the line is worth
# reading once, not forty times.
_restart_busy_reported = False


def ask_own_service_restart(conn, now: str, *, path: Path | None = None
                            ) -> bool:
    """Ask the root helper to restart THIS poller's service. True if asked.

    HIS RULING, 2026-12-09: *"Service restart can be automated on
    gateways, but power cycle should only be done by server"*, and on
    which side this belongs: *"Moving it means an offline gateway can
    still try a restart, but it is a poller change for Opus and the
    server only learns of it afterwards."*

    WHY IT HAD TO MOVE HERE. The restart was the server's first rung, so
    a cabinet that went stuck while the link was down got NO restart at
    all -- the one remedy that costs nothing and needs nobody, withheld
    exactly when the gateway is most alone. The gateway cannot power-cycle
    itself and never will; that stays the server's, counted and rationed.

    THE ORDER IS LOAD-BEARING. `self_restart_at` is written and committed
    BEFORE the request file, because the restart kills the process that
    asked for it: a gateway that asked and forgot would ask again the
    moment it came back, for ever, on a cabinet that is still stuck. The
    same reasoning as writing `play_lockout` before sending LP 0x01. If
    the request cannot be written the record is taken back, so "I spent my
    restart" is never claimed for a restart that was never asked for.

    POLLER ONLY, NEVER THE CLIENT, and never a reboot. The client is what
    carries `rte_framing` to the server, so restarting it would take down
    the channel that reports the outcome. `{"action": "reboot"}` is a word
    this function will not write.
    """
    if conn is not None:
        # ALREADY SPENT ON THIS LOCKOUT. In the poller's own flow the
        # on-disk `exhausted_at` verdict short-circuits
        # `_attempt_midrun_rte_escape` before this is reached a second
        # time, so this guard is the one that holds for any OTHER caller
        # and for a flow that changes shape later. It is not decoration:
        # without it, a caller reaching here twice would ask twice, and
        # each ask replaces the process that made it.
        if read_rte_escape_state(conn).get("self_restart_at"):
            return False

    target = path or RESTART_REQUEST
    if target.exists():
        # The helper removes the request whatever the outcome, so a file
        # still here means it has not run yet -- most likely a release the
        # server is installing. Standing on that would be worse than
        # waiting: the next episode asks again.
        #
        # NOTHING IS RECORDED HERE, and that is the difference between the
        # two ways of not asking. This one is TRANSIENT, and a release
        # restarts the poller itself -- so "could not" must not be written,
        # or the server power-cycles a box in the middle of an install.
        # The other agent's objection of 20:17, and they were right.
        # SAID ONCE, not once per cycle. This is retried on every later
        # cycle while the rung is unspent (see the retry in
        # _attempt_midrun_rte_escape), so a line here would bury the rest
        # of the log for as long as a release takes.
        global _restart_busy_reported
        if not _restart_busy_reported:
            _restart_busy_reported = True
            print(f"[{now}] the installer is busy with an earlier request, "
                  "so this gateway is not asking for its own restart yet. "
                  "It will keep trying while the rung is unspent: a "
                  "release holds that file for seconds and this episode "
                  "lasts until the cabinet recovers.")
        return False

    # ONE COMMIT for "I have given up" and "I am about to ask", because a
    # drain between them reads as "I could not ask". Both guards above
    # have passed, so this is the last moment before the request exists.
    record_rte_escape_exhausted(conn, now, asking=True)

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name("request.json.new")
        temporary.write_text(json.dumps({"action": "restart",
                                         "services": ["poller"]},
                                        sort_keys=True))
        # Renamed into place, not written in place: the helper is watching
        # this path and a half-written request is a request.
        os.replace(temporary, target)
    except OSError as e:
        # No image layout (a lab checkout is a home directory), or no
        # permission. NOT a fault, and the record goes back -- nothing was
        # spent. A drain that shipped the row in between will see it NULL
        # again on the next pass.
        if conn is not None:
            # RECORDED, not left as a NULL to be guessed at. There is no
            # root helper on this box and there will not be one on the
            # next episode either, so this is a fact about the box and the
            # server's next rung is the power cycle. A NULL here would be
            # indistinguishable from an older poller that never had this
            # column -- which would power-cycle every un-upgraded gateway
            # on the floor.
            conn.execute("UPDATE rte_framing SET self_restart_at = NULL, "
                         "self_restart_failed_at = ?, "
                         "synced_at = NULL WHERE id = 1", (now,))
            _safe_commit(conn, now)
        print(f"[{now}] cannot ask for a restart of this gateway's poller "
              f"({e}); there is no root helper on this box. The server's "
              "power cycle is the next rung.")
        return False

    print(f"[{now}] ASKING FOR A RESTART OF THIS GATEWAY'S POLLER. Three "
          "brief play lockouts did not clear the cabinet's real time event "
          "mode, and a restart is the one remedy that costs nothing and "
          "needs nobody -- it reopens the port and sends the 'events off' "
          "long poll from a separate process on a quiet wire. This gateway "
          "does NOT power-cycle itself: that is the server's, rationed to "
          "once in two hours, and it is the next rung if this does not "
          "work.")
    _record_poll_error(
        conn, now, "rte_framing", "RteSelfRestartAsked",
        "the gateway asked the root helper to restart its own poller "
        "service after spending three brief play lockouts on a cabinet "
        "still in real time event mode. His ruling of 2026-12-09: the "
        "restart is the gateway's, so an offline gateway can still try "
        "it; the power cycle stays the server's. This row is how the "
        "restart is attributed in the server's log -- a poller_lifecycle "
        "stop reads 'signal 15' whoever asked for it.")
    return True


def escalate_spent_self_restart(conn, now: str) -> bool:
    """The gateway spent its own restart and the cabinet is still stuck.

    True if this call set `escalated_at`.

    THE CONTRACT THE OTHER AGENT ASKED FOR, in place of a column of their
    own: *"If your self-restart ends in the same flag being set when the
    cabinet is still stuck afterwards, I need no new column and my restart
    rung simply stops being reached."*

    `escalated_at` already means "a restart does not fix this cabinet" to
    the server's ladder -- the operator ruled on 2026-12-09 that it enters
    at the REBOOT rung -- and the meaning is the same whether the evidence
    is three stuck STARTS or one restart this gateway asked for itself and
    watched fail.

    CALLED AFTER THE START-UP ESCAPE, never before: the escape is the
    thing that might still have cleared it, so calling this first would be
    a verdict on a remedy that had not been tried yet.
    """
    if conn is None:
        return False
    escape = read_rte_escape_state(conn)
    if not escape.get("self_restart_at") or escape.get("escalated_at"):
        return False
    try:
        conn.execute("UPDATE rte_framing SET escalated_at = ?, "
                     "synced_at = NULL WHERE id = 1", (now,))
        _safe_commit(conn, now)
    except sqlite3.Error:
        return False
    detail = (
        "THIS GATEWAY RESTARTED ITS OWN POLLER AND THE CABINET IS STILL "
        "IN REAL TIME EVENT MODE. The restart was asked for at "
        f"{escape['self_restart_at']}, this run is the result, and the "
        "start-up escape has just failed too -- so the one remedy that "
        "costs nothing and needs nobody is spent. THE NEXT RUNG IS THE "
        "SERVER'S POWER CYCLE, rationed to once per gateway in two hours; "
        "a person is told only if that fails as well, and they must be "
        "told to POWER-CYCLE THE CABINET, not this box: SS12 requires the "
        "ordinary mode on power up of the MACHINE. Until then this "
        "cabinet's meters are not to be trusted and its events are not "
        "being filed.")
    print(f"[{now}] ALERT: {detail}", file=sys.stderr)
    _record_poll_error(conn, now, "rte_framing",
                       "RteSelfRestartDidNotClearIt", detail)
    return True


def record_rte_framing_ok(conn, now: str, recovered_by: str | None = None
                          ) -> None:
    """Ordinary framing: the count goes back to zero.

    CONSECUTIVE means consecutive. A clean start between two stuck ones
    is a cabinet that recovered, and carrying the old count past it would
    escalate on three stuck starts spread over three weeks -- which is
    three unclean stops, not a cabinet that cannot escape.

    `recovered_by` ('startup' or 'midrun') records that something was
    WRONG and this cleared it, which is a different fact from "the
    framing was ordinary all along". **His bookkeeping notification is
    this field:** *"a successful reboot and resolution will be
    notification for bookkeeping"*. The gateway cannot know the server
    rebooted it -- but `recovered_by = 'startup'` arriving after the
    server issued a reboot is the server's own answer, and it needs no
    channel from the server to the gateway to get it.

    Without it the recovery would be an ABSENCE: the row would simply
    stop saying "stuck", and "it cleared" would be indistinguishable from
    "it was never stuck" -- the project's own rule that *"we read it and
    it was empty"* and *"we never read it"* are different facts.
    """
    if conn is None:
        return
    try:
        conn.execute(
            "INSERT INTO rte_framing (id, consecutive_stuck, first_stuck_at, "
            "last_stuck_at, last_code, escalated_at, epoch_id) "
            "VALUES (1, 0, NULL, NULL, NULL, NULL, "
            "(SELECT id FROM machine_epochs WHERE ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1)) "
            # `last_stuck_at` and `last_code` are KEPT across a reset on
            # purpose -- the last stuck byte is the diagnostic this table
            # exists for -- but they are the OLD cabinet's across an epoch
            # change, so a swap clears them rather than relabelling them.
            # Same catch as the counting site below.
            "ON CONFLICT (id) DO UPDATE SET consecutive_stuck = 0, "
            "first_stuck_at = NULL, escalated_at = NULL, "
            "last_stuck_at = CASE WHEN rte_framing.epoch_id "
            "IS NOT excluded.epoch_id THEN NULL "
            "ELSE rte_framing.last_stuck_at END, "
            "last_code = CASE WHEN rte_framing.epoch_id "
            "IS NOT excluded.epoch_id THEN NULL "
            "ELSE rte_framing.last_code END, "
            # THE ESCAPE STATE CLEARS HERE AND NOWHERE ELSE. A restart does
            # not clear `exhausted_at` -- only a cabinet that actually came
            # back does -- which is what stops a reboot from buying the
            # poller three fresh lockouts and the server a second reboot.
            # AND THE GATEWAY'S OWN RESTART IS GIVEN BACK. The cabinet
            # came back, so the next episode -- whenever it is -- gets the
            # free remedy again before the server spends a rationed one.
            "escape_attempts = 0, exhausted_at = NULL, "
            "self_restart_at = NULL, self_restart_failed_at = NULL, "
            # ONLY WHEN SOMETHING WAS WRONG. Called at a start whose framing
            # was ordinary all along, this must not invent a recovery: the
            # server would read a bookkeeping event for a cabinet that never
            # faltered.
            # A SWAPPED CABINET DID NOT RECOVER; THE OLD ONE DID.
            # Every other field here is guarded against the epoch change
            # (CLAUDE.md rule 5, the other agent's catch of 2026-12-04: an
            # untouched value in a single-row state table that refreshes its
            # epoch gets RELABELLED as the new cabinet's). These three were
            # not, so a cabinet that never faltered reported the previous
            # one's `recovered_at`, `recovered_by` and `recoveries`.
            #
            # IT FAILS TOWARDS SILENCE, which is why it is worth the lines:
            # the server tells "my reboot resolved it" from "my reboot did
            # not" by exactly these fields, so a stale recovery can suppress
            # the loud notification the operator asked for on 2026-12-09.
            #
            # The epoch branch cannot swallow a real recovery: by the time
            # one is recorded, `record_rte_framing_stuck` or
            # `record_rte_escape_attempt` has already written this row under
            # the current epoch, so the epochs match on that call.
            "recovered_at = CASE "
            "WHEN rte_framing.epoch_id IS NOT excluded.epoch_id THEN NULL "
            "WHEN ?2 IS NOT NULL AND "
            "(rte_framing.exhausted_at IS NOT NULL "
            "OR rte_framing.consecutive_stuck > 0 "
            "OR rte_framing.escape_attempts > 0) "
            "THEN ?1 ELSE rte_framing.recovered_at END, "
            "recovered_by = CASE "
            "WHEN rte_framing.epoch_id IS NOT excluded.epoch_id THEN NULL "
            "WHEN ?2 IS NOT NULL AND "
            "(rte_framing.exhausted_at IS NOT NULL "
            "OR rte_framing.consecutive_stuck > 0 "
            "OR rte_framing.escape_attempts > 0) "
            "THEN ?2 ELSE rte_framing.recovered_by END, "
            "recoveries = CASE "
            "WHEN rte_framing.epoch_id IS NOT excluded.epoch_id THEN 0 "
            "ELSE rte_framing.recoveries + CASE WHEN ?2 IS NOT NULL "
            "AND (rte_framing.exhausted_at IS NOT NULL "
            "OR rte_framing.consecutive_stuck > 0 "
            "OR rte_framing.escape_attempts > 0) THEN 1 ELSE 0 END END, "
            # A CHANGED ROW IS A ROW THE SERVER HAS NOT SEEN.
            "synced_at = NULL, "
            "epoch_id = excluded.epoch_id", (now, recovered_by))
        _safe_commit(conn, now)
    except sqlite3.Error:
        pass


def record_rte_framing_stuck(conn, now: str, code: int | None,
                             detail: str) -> int:
    """Count this start, raise at the threshold, return the count.

    The row is written BEFORE the alert is decided, so a run that dies
    immediately afterwards still contributed its count. That is the whole
    point: the thing being counted is runs that do not survive.
    """
    count, _first, escalated = read_rte_framing(conn)
    count += 1
    if conn is None:
        return count
    try:
        conn.execute(
            "INSERT INTO rte_framing (id, consecutive_stuck, first_stuck_at, "
            "last_stuck_at, last_code, epoch_id) VALUES (1, 1, ?, ?, ?, "
            "(SELECT id FROM machine_epochs WHERE ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1)) "
            # A NEW EPOCH STARTS THE COUNT AGAIN, and this was wrong
            # BEFORE the epoch column existed -- the column only made it
            # visible. The other agent's catch, 2026-12-04, against
            # CLAUDE.md rule 5: a single-row state table that refreshes its
            # epoch on conflict must not leave an untouched value behind,
            # or that value is relabelled as the new cabinet's.
            #
            # "Three consecutive stuck frames" is a statement about ONE
            # cabinet's link. Accumulating across a swap inflates it and
            # can escalate on evidence from two machines, and
            # `first_stuck_at` would point at a stuck frame on the cabinet
            # that was wheeled out. `escalated_at` likewise: an escalation
            # raised for the old link must not silence the new one.
            #
            # `IS NOT` rather than `!=` because either side may be NULL,
            # and in SQLite `NULL != 5` is NULL -- which would make the
            # CASE fall through to the accumulating branch exactly when
            # the epoch is unknown.
            "ON CONFLICT (id) DO UPDATE SET "
            "consecutive_stuck = CASE WHEN rte_framing.epoch_id "
            "IS NOT excluded.epoch_id THEN 1 "
            "ELSE rte_framing.consecutive_stuck + 1 END, "
            "first_stuck_at = CASE WHEN rte_framing.epoch_id "
            "IS NOT excluded.epoch_id THEN excluded.first_stuck_at "
            "ELSE COALESCE(rte_framing.first_stuck_at, "
            "excluded.first_stuck_at) END, "
            "escalated_at = CASE WHEN rte_framing.epoch_id "
            "IS NOT excluded.epoch_id THEN NULL "
            "ELSE rte_framing.escalated_at END, "
            "last_stuck_at = excluded.last_stuck_at, "
            "last_code = excluded.last_code, "
            # A CHANGED ROW IS A ROW THE SERVER HAS NOT SEEN, and this was
            # the one writer of the four that forgot it (2026-12-09). The
            # `synced_at` column was added to this table the day before and
            # three writers were taught to clear it; this one was not
            # touched, so after the first drain it changed
            # `consecutive_stuck` on disk and left the row marked sent.
            #
            # WHAT THAT COST, and it is the operator's new rule that
            # exposed it: after the server reboots a gateway, the restarted
            # poller's ONLY write to this table is this one -- the startup
            # escape records a poll_error, not a framing row. So the row did
            # not re-drain, and the server could not observe that its reboot
            # had NOT resolved the fault. His "if reboot doesn't resolve the
            # issue, server notifies loudly through CMS" had nothing to fire
            # on. The escalating count was invisible off the box too, from
            # the second stuck start onwards.
            "synced_at = NULL, "
            # AND THE RECOVERY FIELDS, because at START-UP this is the
            # FIRST write under a new epoch -- so a swapped cabinet would
            # keep the old one's recovery here no matter how carefully the
            # other two writers were guarded. Found by the test for the
            # guard itself: the new cabinet's own recovery came out as its
            # SECOND, having inherited the previous one's count.
            "recovered_at = CASE WHEN rte_framing.epoch_id "
            "IS NOT excluded.epoch_id THEN NULL "
            "ELSE rte_framing.recovered_at END, "
            "recovered_by = CASE WHEN rte_framing.epoch_id "
            "IS NOT excluded.epoch_id THEN NULL "
            "ELSE rte_framing.recovered_by END, "
            "recoveries = CASE WHEN rte_framing.epoch_id "
            "IS NOT excluded.epoch_id THEN 0 "
            "ELSE rte_framing.recoveries END, "
            # Same for the gateway's own restart: the new cabinet's, or
            # nobody's.
            "self_restart_at = CASE WHEN rte_framing.epoch_id "
            "IS NOT excluded.epoch_id THEN NULL "
            "ELSE rte_framing.self_restart_at END, "
            "self_restart_failed_at = CASE WHEN rte_framing.epoch_id "
            "IS NOT excluded.epoch_id THEN NULL "
            "ELSE rte_framing.self_restart_failed_at END, "
            "epoch_id = excluded.epoch_id",
            (now, now, int(code) if code is not None else None))
        _safe_commit(conn, now)
    except sqlite3.Error:
        return count

    _record_poll_error(conn, now, "rte_framing", "RteFramingStuck", detail)

    if count >= RTE_STUCK_STARTS_BEFORE_ALERT and not escalated:
        # RAISED ONCE, not re-raised per start. A row per start is already
        # in poll_errors; a second, louder row on every restart would bury
        # the first alert under its own repetitions, and the server would
        # see a flood where the fact is singular: this cabinet is stuck.
        message = (
            f"CABINET STUCK IN REAL TIME EVENT MODE across {count} "
            "consecutive gateway starts. LP 0x0E 00 has been sent and "
            "pre-empted every time (SS12.3 lets a queued event pre-empt "
            "any long poll, and the escape is a long poll), which is what "
            "a cabinet in continuous play does. THIS WILL NOT CLEAR BY "
            "RESTARTING THE GATEWAY. Stop play on the machine, or "
            "power-cycle it -- SS12 requires the ordinary mode on power "
            "up. Until then this gateway's readings from this cabinet are "
            "misframed and it will not interrogate it.")
        print(f"[{now}] ALERT: {message}", file=sys.stderr)
        _record_poll_error(conn, now, "rte_framing", "RteStuckEscalated",
                           message)
        try:
            # `synced_at = NULL` HERE TOO, AND IT IS NOT BELT-AND-BRACES.
            #
            # The INSERT above cleared it, but the gateway CLIENT is a
            # separate process draining on its own cadence, and between
            # that commit and this one there are two poll_errors writes and
            # a print. If the drain lands in that window it takes the row,
            # stamps `synced_at`, and this UPDATE then changes
            # `escalated_at` on a row marked sent -- so the server never
            # learns the flag was set.
            #
            # WHAT MAKES A RARE RACE PERMANENT: this is a latch, written
            # once per epoch (`and not escalated`). Lose the race on that
            # one occasion and it is NEVER retried; the flag sits on disk
            # unsent for the rest of the epoch.
            #
            # AND IT IS LOAD-BEARING AS OF 2026-12-09: the operator ruled
            # that this flag makes the ladder enter at the REBOOT rung,
            # because three stuck starts have already proved a restart does
            # not fix this cabinet. A flag that does not arrive costs the
            # cabinet a restart it has been shown not to need.
            conn.execute("UPDATE rte_framing SET escalated_at = ?, "
                         "synced_at = NULL WHERE id = 1", (now,))
            _safe_commit(conn, now)
        except sqlite3.Error:
            pass
    return count


def framing_is_stuck(outcome: str) -> bool:
    """Whether a recover_stuck_rte() outcome says the mode is STILL on.

    ONE DEFINITION, because this string match lived in three places and a
    fourth was about to be added for the mid-run escape. Three copies of a
    substring test against prose is three chances for one of them to drift
    when the prose changes -- and the one that drifts silently stops
    noticing a stuck cabinet.

    Two outcomes count as stuck, and they are different faults with the
    same consequence: LP 0x0E went out and the mode is still on, or LP
    0x0E could not be sent at all (SS12.3 pre-empted it). Everything else
    -- ordinary framing, a cleared mode, a probe that could not run --
    is not stuck.
    """
    return ("STILL on after LP 0x0E" in outcome
            or "disabling it FAILED" in outcome)


def recover_stuck_rte(client, address: int | None = None) -> tuple[str, int | None]:
    """Clear real time event mode left on by an unclean stop, before anything
    else reads the wire.

    Returns (what happened, the exception code the probe consumed or None).

    WHY THIS EXISTS. The teardown that disables RTE is not guaranteed to
    succeed: LP 0x0E's acknowledgement can itself be pre-empted by a queued
    event (§12.3), and on 2026-11-02 that is exactly what happened -- a soak
    was stopped with SIGTERM, the service started, and its interrogation
    logged "exception 0x01 during interrogation: unknown/unassigned code 0x01"
    three times. The service unit's ExecStartPre, which exists for this, had
    also failed.

    Each of those mis-read polls is worse than a wrong log line: it consumes
    ONE BYTE of a multi-byte Table 12.5 frame and leaves the rest in the
    buffer, so the long polls that follow are misframed. The identity and
    configuration an interrogation reads in that state cannot be trusted.

    The transport resets the input buffer before every exchange, so the
    half-frame left by the probe is discarded by the disable poll itself.
    """
    # The poller gets its address from the .ini through connect_from_config,
    # not from argparse, so the client is the only thing that knows it.
    if address is None:
        address = getattr(client, "address", None)
    if address is None:
        return ("skipped: this client does not expose its address", None)
    try:
        code = client.general_poll()
    except SASError as e:
        return (f"could not probe the cabinet's framing ({type(e).__name__}: {e})",
                None)
    if not rte_looks_stuck(code, address):
        return ("ordinary framing", int(code))
    try:
        client.enable_real_time_events(False)
    except SASError as e:
        return (f"the cabinet answered general polls with its own address "
                f"(0x{int(code):02X}), so real time event mode was still on, "
                f"and disabling it FAILED ({type(e).__name__}: {e}). Readings "
                "from this run's interrogation are suspect.", None)
    try:
        again = client.general_poll()
    except SASError as e:
        return (f"disabled a stuck real time event mode, but the confirming "
                f"poll failed ({type(e).__name__}: {e})", None)
    if rte_looks_stuck(again, address):
        return (f"real time event mode is STILL on after LP 0x0E "
                f"(0x{int(again):02X}); power-cycle the cabinet -- §12 requires "
                "the ordinary mode on power up", None)
    return (f"real time event mode had been left ON (general poll answered "
            f"0x{int(code):02X}, this machine's own address); disabled it, and "
            f"the next poll answered 0x{int(again):02X}", int(again))


RTE_ESCAPE_REASON = "rte framing escape: LP 0x0E 00 pre-empted by the flood"


def _retry_rte_escape(client, conn, state, now: str, because: str,
                      recovered_by: str = "midrun") -> bool:
    """One more LP 0x0E 00 with the event flood stopped. True if it cleared.

    Shared by the two ways the flood gets stopped -- the Table C-7 gate's
    lockout, which is already being held for its own reasons, and the
    brief lockout below, which exists only for this. The bookkeeping is
    identical and was worth having in one place: a recovery has to clear
    the on-disk count, or the next start escalates a cabinet that is fine.
    """
    print(f"  Retrying the real time event escape {because}: LP 0x0E 00 "
          "was being pre-empted by the event flood it was trying to stop "
          "(SS12.3).")
    again, again_code = recover_stuck_rte(client)
    print(f"  framing check, second attempt: {again}")
    if framing_is_stuck(again):
        return False
    record_rte_framing_ok(conn, utc_now(), recovered_by=recovered_by)
    if again_code is not None and again_code != ExceptionCode.NONE:
        _dispatch_exception(client, conn, utc_now(), again_code,
                            source="startup-backlog", state=state)
        _safe_commit(conn, utc_now())
    return True


def rte_escape_under_brief_lockout(client, conn, state, now: str,
                                   recovered_by: str = "midrun") -> bool:
    """Lock play out for ONE long poll so LP 0x0E 00 can land, then give
    play straight back. True if the framing cleared.

    THE OPERATOR'S DECISION, LAB-PENDING 19, 2026-12-05. Three ways to
    close that item's gap were put to him and he took the middle one:

        "my decision is send LP 0x01 purely for the escape ... The lockup
         will be momentarily; so it doesn't hurt anything."

    WHAT THE GAP WAS. SS12.3 lets a queued event pre-empt a long poll, and
    a cabinet stuck in real time event mode produces events faster than
    LP 0x0E 00 can get through -- so the one poll that would stop the
    flood is the poll the flood blocks. Until this existed, the escape was
    retried only when the C-7 gate happened to be holding a lockout, so a
    floor gateway without --disable-gaming-until-c7-verdict counted the
    fault, escalated it, refused to interrogate, and waited for a person
    to walk over and power-cycle the cabinet.

    WHY THIS IS NOT A GENERAL LICENCE, and nothing here may grow into
    one. His standing rule is that "remotely disabling a gaming machine is
    opted into, never inherited", and this is its one bounded exception,
    bounded four ways:

      * it lasts ONE long poll, and the start-up is in a `finally`, so an
        exception on the way out still gives play back;
      * the claim is written to `play_lockout` first, so a process killed
        inside those few milliseconds is cleaned up by
        release_orphaned_lockout() on the next start -- the same net the
        C-7 gate relies on, and the only one that survives a SIGKILL;
      * it does NOT set state.gaming_disabled_at. That field is the C-7
        gate's claim and release_c7_play_lockout() keys off it; borrowing
        it would make a 90-second bound think it owned this lockout;
      * it happens only on a cabinet whose framing is already stuck,
        which is a cabinet whose readings this gateway has already
        decided to disbelieve. It is not a judgement about a machine
        somebody is playing successfully.

    THE LINK IS ALREADY PROVEN, which is why seed_meter_baseline() is not
    repeated here. His rule from 2026-11-29 -- "make sure that sas
    communication is successful" before sending a lockout -- exists so
    that an LP 0x01 sent into silence is not recorded as a lockout that
    happened. A stuck verdict is reachable only through a general_poll()
    that ANSWERED, so there is a reply in hand before this is called. A
    long poll is a weaker bet: in the "disabling it FAILED" case one has
    just been pre-empted, so LP 0x01 may be pre-empted too. That is not
    guessed at -- it is recorded, and nothing is claimed.
    """
    # THE CLAIM BEFORE THE LOCKOUT, for the reason given at the C-7 gate:
    # a signal between the send and the row left a cabinet disabled with
    # nothing to release it. A row with no lockout costs one ignored
    # LP 0x02; a lockout with no row costs an unplayable machine.
    _persist_lockout(conn, now, True, RTE_ESCAPE_REASON)
    try:
        client.send_shutdown()
    except SASError as exc:
        _persist_lockout(conn, now, False)      # never disabled; no claim
        detail = (f"could not lock the cabinet out for the real time event "
                  f"escape: {type(exc).__name__}: {exc}. That is the same "
                  "pre-emption that blocked LP 0x0E 00, so it is the fault "
                  "itself rather than a second one. The framing stays "
                  "stuck, the escalation stands, and this cabinet needs a "
                  "power cycle.")
        print(f"[{now}] {detail}", file=sys.stderr)
        _record_poll_error(conn, now, "rte_framing", "RteEscapeLockoutFailed",
                           detail)
        return False

    print(f"[{now}] Cabinet LOCKED OUT OF PLAY (LP 0x01) for ONE long poll, "
          "purely to stop the event flood so LP 0x0E 00 can land. This is "
          "NOT the Table C-7 gate and has no 90s bound: play is given back "
          "in the same breath. LAB-PENDING 19, the operator's decision.")
    try:
        return _retry_rte_escape(client, conn, state, now,
                                 "now that play is briefly locked out",
                                 recovered_by=recovered_by)
    finally:
        try:
            client.send_startup()
        except SASError as exc:
            detail = (f"THE CABINET MAY STILL BE LOCKED OUT. Play was "
                      f"disabled for the real time event escape and the "
                      f"start-up failed: {type(exc).__name__}: {exc}. The "
                      "row in play_lockout stands, so the next start of "
                      "this poller clears it; to clear it now, run "
                      "'python3 examples/play_lockout.py <gateway.ini> "
                      "--enable'.")
            print(f"[{now}] {detail}", file=sys.stderr)
            _record_poll_error(conn, now, "rte_framing",
                               "RteEscapeStartupFailed", detail)
        else:
            _persist_lockout(conn, now, False)
            print(f"[{now}] Play GIVEN BACK (LP 0x02) after the real time "
                  "event escape.")


def _attempt_midrun_rte_escape(client, conn, state, now: str,
                               mono_now: float) -> bool:
    """The brief-lockout escape, mid-run and bounded. True if it cleared.

    LAB-PENDING 19's last open tail, and the operator's word on it:
    *"Let's build the mid-run RTE escape."*

    WHAT WAS MISSING. A cabinet that entered real time event mode mid-run
    got ONE LP 0x0E from the dispatch, and if the event flood pre-empted
    it (SS12.3) that was the end: the poller stayed up, filed nothing from
    those polls, and the cabinet stayed stuck until somebody restarted the
    poller -- where the startup escape would finally clear it. **The
    mechanism and the cure are identical to startup's**, so this reuses
    both: the gate's lockout if one is already held, a brief borrowed one
    if not.

    WHY IT IS BOUNDED WHEN STARTUP'S IS NOT. Startup happens once; this
    loop runs fifteen times a minute. An unbounded escape on a cabinet
    that will not leave the mode is a machine disabled every cycle for no
    gain, which is the opposite of the point. So: five minutes between
    attempts, three attempts, then say the cabinet needs a power cycle and
    stop. His ruling licensed a momentary lockup -- *"The lockup will be
    momentarily; so it doesn't hurt anything"* -- not a permanent one.

    AND A SUCCESS RE-ARMS THE CHEAP CURE. `rte_recovery_attempted` is once
    per RUN, so without clearing it a second episode hours later would
    never get the plain LP 0x0E that usually suffices, and would go
    straight to borrowing a lockout.
    """
    # THE ON-DISK VERDICT OUTRANKS THIS PROCESS'S COUNTER, and that is
    # what makes his reboot step safe to build.
    #
    # His sequence, 2026-12-09: the gateway tries, then the SERVER tries a
    # remote reboot, and a person is told only if that fails too. A reboot
    # resets every in-memory counter -- so without reading the row back, the
    # restarted poller would spend THREE MORE brief lockouts re-reaching the
    # conclusion it had already reached and written down, and the server
    # would see a fresh "exhausted" and reboot again. A machine disabled on
    # every turn of a loop.
    #
    # Same epoch only: a cabinet swap is a different cabinet, and the old
    # one's verdict is not evidence about this one.
    stored = read_rte_escape_state(conn)
    if (stored.get("exhausted_at")
            and stored.get("epoch_id") == _current_epoch(conn)):
        # THE FREE RUNG IS NOT GIVEN UP BECAUSE OF ONE BUSY INSTANT.
        #
        # The exhaustion branch below runs ONCE per episode, so a restart
        # that could not be asked for at that moment -- the installer was
        # mid-release, the one transient reason -- was never asked for
        # again, and the episode went to the server's rationed power cycle
        # having never spent the remedy that costs nothing. A release
        # occupies that file for seconds; an episode lasts until the
        # cabinet recovers.
        #
        # So while the rung is UNSPENT (neither asked nor recorded as
        # impossible) it is retried on later cycles. It can only succeed
        # once, and the cost of a failure is one `Path.exists()`.
        if (not stored.get("self_restart_at")
                and not stored.get("self_restart_failed_at")
                and not stored.get("escalated_at")):
            if ask_own_service_restart(conn, now):
                return False
        if not state.rte_escape_exhausted_reported:
            state.rte_escape_exhausted_reported = True
            print(f"[{now}] real time event mode is still on, and this "
                  f"gateway already spent its {RTE_MIDRUN_ESCAPE_MAX} brief "
                  f"lockouts on it at {stored['exhausted_at']} -- a figure "
                  "that survived whatever restarted this poller. Not "
                  "attempting more: the server has the row and the next "
                  "move is its reboot, then a person.")
        return False

    if state.rte_escape_failures >= RTE_MIDRUN_ESCAPE_MAX:
        if not state.rte_escape_exhausted_reported:
            state.rte_escape_exhausted_reported = True
            # THE ASK COMES FIRST, and the order is the point.
            #
            # `ask_own_service_restart()` records "given up" AND "about to
            # ask" in ONE commit, so there is no instant where the drain
            # can ship `exhausted_at` set with `self_restart_at` NULL --
            # the pair that means "this gateway could not restart itself".
            # Recording the giving-up first, as this did until the other
            # agent caught it, puts that instant back.
            #
            # If it declines (already spent, no root helper, or the
            # installer is busy) the giving-up is recorded on its own,
            # below -- and then that pair is TRUE.
            # THE NEXT RUNG IS THIS GATEWAY'S OWN, as of his ruling of
            # 2026-12-09, and it is tried before anything is said about
            # the server. The function declines if it has already been
            # spent on this lockout; reaching here twice in one epoch is
            # anyway prevented earlier, by the on-disk `exhausted_at`
            # verdict at the top of this function.
            #
            # There is no "already spent" message here, deliberately: it
            # would be unreachable. The gateway learns that its restart
            # did not work at the NEXT START-UP, where
            # escalate_spent_self_restart() says so and sets the flag the
            # server's ladder reads.
            asked = ask_own_service_restart(conn, now)
            if not asked:
                record_rte_escape_exhausted(conn, now)
            next_rung = (
                "A RESTART OF THIS GATEWAY'S POLLER HAS BEEN ASKED FOR and "
                "this process is about to be replaced; if the cabinet is "
                "still stuck when it comes back, the server's power cycle "
                "is the next rung."
                if asked else
                "THIS GATEWAY DID NOT ASK FOR ITS OWN RESTART (already "
                "spent on this lockout, no root helper on this box, or the "
                "installer is busy), so the next rung is the SERVER'S "
                "POWER CYCLE, rationed to once per gateway in two hours.")
            detail = (
                f"real time event mode is STILL on after "
                f"{RTE_MIDRUN_ESCAPE_MAX} brief play lockouts, each one a "
                f"deliberate attempt to stop the event flood so LP 0x0E 00 "
                f"could land. THIS CABINET NEEDS A POWER CYCLE -- SS12 "
                f"requires the ordinary mode on power up, and nothing this "
                f"gateway can send has worked. No further lockouts will be "
                f"attempted: disabling a machine every cycle for a cure that "
                f"does not take is a self-inflicted outage, and this verdict "
                f"is on disk so a restart does not buy three more. "
                f"EVERY general poll from this cabinet is a Table 12.5 "
                f"address byte meanwhile, so its events are NOT being "
                f"filed and its meters are not to be trusted. "
                f"{next_rung} The row this wrote is what the server reads, "
                f"and it drains. A person being told should be told to "
                f"POWER-CYCLE THE CABINET, not the gateway: SS12 requires "
                f"the ordinary mode on power up of the MACHINE, and if the "
                f"mode is latched in the cabinet no amount of restarting or "
                f"rebooting this box reaches it.")
            print(f"[{now}] ALERT: {detail}", file=sys.stderr)
            _record_poll_error(conn, now, "rte_framing",
                               "RteMidRunEscapeExhausted", detail)
        return False

    last = state.rte_escape_last_mono
    if last is not None and (mono_now - last) < RTE_MIDRUN_ESCAPE_COOLDOWN_S:
        return False                 # quietly: the cooldown is the point
    state.rte_escape_last_mono = mono_now

    # NEVER CRASH THE CYCLE OVER A RECOVERY. The same rule the dispatch is
    # built on, one layer out: this is a cure for a fault, and a cure that
    # raises leaves the fault plus a dead cycle.
    try:
        if state.gaming_disabled_at is not None:
            cleared = _retry_rte_escape(
                client, conn, state, now,
                "while the Table C-7 lockout is already held")
        else:
            cleared = rte_escape_under_brief_lockout(client, conn, state, now)
    except Exception as e:                      # noqa: BLE001
        state.rte_escape_failures += 1
        detail = (f"the mid-run real time event escape itself failed "
                  f"({type(e).__name__}: {e}). Attempt "
                  f"{state.rte_escape_failures} of "
                  f"{RTE_MIDRUN_ESCAPE_MAX}; the cabinet is still in real "
                  f"time event mode and its events are not being filed.")
        print(f"[{now}] {detail}", file=sys.stderr)
        _record_poll_error(conn, now, "rte_framing",
                           "RteMidRunEscapeFailed", detail)
        return False

    if cleared:
        state.rte_escape_failures = 0
        state.rte_escape_exhausted_reported = False
        state.rte_recovery_attempted = False
        detail = ("RECOVERED MID-RUN: real time event mode is off and the "
                  "framing is ordinary again. The brief play lockout is "
                  "what cleared it, so no power cycle is needed and nobody "
                  "has to walk over. Events from this cabinet are being "
                  "filed again.")
        print(f"[{now}] {detail}")
        _record_poll_error(conn, now, "rte_framing",
                           "RteMidRunEscapeRecovered", detail)
        return True

    state.rte_escape_failures += 1
    on_disk = record_rte_escape_attempt(conn, now, failed=True)
    detail = (f"the brief play lockout did not clear real time event mode. "
              f"Attempt {state.rte_escape_failures} of "
              f"{RTE_MIDRUN_ESCAPE_MAX} in this process ({on_disk} on "
              f"disk, which is the figure that survives a restart), and the "
              f"next one is at least {RTE_MIDRUN_ESCAPE_COOLDOWN_S:.0f}s "
              f"away. The cabinet's events are not being filed while this "
              f"lasts.")
    print(f"[{now}] {detail}", file=sys.stderr)
    _record_poll_error(conn, now, "rte_framing", "RteMidRunEscapeFailed",
                       detail)
    return False


def usable_serial(identity: dict | None) -> str | None:
    """The serial number, or None if the machine did not really give one.

    §4.4 lets a cabinet ignore LP 0x54 entirely, and this project's own lab
    EGM does. Others answer with a placeholder -- an empty string, all zeros,
    "n/a" -- which passes a `is not None` test and is not an identity.
    survey_store.py learned this on the floor on 2026-10-27, where an IGT
    cabinet reported asset 7 and serial "7": non-empty, not all zeros, not
    "n/a", and reads like a real serial in a report. The placeholder list is
    imported from there rather than copied so the two cannot drift.
    """
    if not identity:
        return None
    serial = (identity.get("serial_number") or "").strip()
    if is_placeholder_identifier(serial):
        return None
    # A "serial" that is just the asset number re-typed identifies nothing
    # the asset number does not already identify.
    asset = identity.get("asset_number")
    if asset not in (None, 0) and serial == str(asset):
        return None
    return serial


def usable_asset(identity: dict | None) -> int | None:
    """The asset number, or None if it was never assigned.

    Zero is not an asset number: it is the field's unset value. SAS carries
    it as a 4-byte little-endian BINARY integer (decode_binary_le), so a
    letter is not representable in it at all -- the operator's "we always use
    numbers, never letters" convention is satisfied by the protocol itself,
    and there is nothing here to validate.
    """
    if not identity:
        return None
    asset = identity.get("asset_number")
    return None if asset in (None, 0) else int(asset)


def machine_key(identity: dict | None) -> tuple[str, str] | None:
    """Which identifier this cabinet can actually be known by, and which one
    it is. ('serial', '000106719'), ('asset', '246'), or None.

    THE FALLBACK IS AN OPERATIONAL REQUIREMENT, not a convenience. Not every
    machine announces a serial over SAS; on the Belize and Trinidad floors the
    asset number is the identifier that is always present, never reissued, and
    -- in Trinidad -- unique across all three properties, so it is a sound key
    where the serial is absent.

    It is a WEAKER key and the caller is told which it got. A serial is burned
    in and survives a RAM clear; an asset number is typed in by an operator and
    a RAM clear wipes it. An epoch keyed on an asset number is evidence about
    a machine's identity that a RAM clear can erase.
    """
    serial = usable_serial(identity)
    if serial is not None:
        return ("serial", serial)
    asset = usable_asset(identity)
    if asset is not None:
        return ("asset", str(asset))
    return None


# SYSTEMD WATCHDOG. A dead poller restarts itself; a HUNG one does not.
#
# Operator, 2026-11-15: after commissioning the server re-provisions the
# HMAC key, technicians lose SSH, "and we don't want them to restart the
# gateway through its power button". Restart=always covers a process that
# EXITED. It cannot see one that is alive, holding the serial port, and no
# longer polling -- which is the failure the server would otherwise have to
# notice and command a restart for, over a link that may be the thing that
# broke.
#
# WatchdogSec closes it locally. systemd kills and restarts the unit when
# the pings stop, with no new inbound command and no new attack surface.
#
# PINGED FROM THE INNER POLL, NOT THE CYCLE. A cycle can legitimately run
# for tens of seconds -- the lab has measured 185s, and a drain-priority
# sweep is routinely 10-20s -- so a watchdog keyed on cycles would need an
# interval so long it would catch nothing. Every exchange pings instead, so
# WatchdogSec can be 60s and still never fire on a healthy sweep: a sweep
# IS exchanges.
#
# No dependency: sd_notify is a datagram to the socket in $NOTIFY_SOCKET.
# Absent (run by hand, or Type=simple) the whole thing is a no-op.
_WATCHDOG_SOCK = None
_WATCHDOG_ADDR = None
_WATCHDOG_EVERY_S = 5.0
_watchdog_last = 0.0


def _watchdog_setup() -> bool:
    """Open the notify socket once. False when not under systemd."""
    global _WATCHDOG_SOCK, _WATCHDOG_ADDR
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    # A leading '@' is Linux's abstract namespace, spelled with a NUL.
    _WATCHDOG_ADDR = "\0" + addr[1:] if addr.startswith("@") else addr
    try:
        import socket as _socket
        _WATCHDOG_SOCK = _socket.socket(_socket.AF_UNIX, _socket.SOCK_DGRAM)
    except OSError:
        _WATCHDOG_SOCK = None
        return False
    return True


def _watchdog_notify(message: bytes = b"WATCHDOG=1",
                     monotonic_fn=time.monotonic) -> None:
    """Best-effort ping, rate-limited. Never raises: a missing watchdog
    must not be able to stop a gateway polling."""
    global _watchdog_last
    if _WATCHDOG_SOCK is None:
        return
    if message == b"WATCHDOG=1":
        now = monotonic_fn()
        if now - _watchdog_last < _WATCHDOG_EVERY_S:
            return
        _watchdog_last = now
    try:
        _WATCHDOG_SOCK.sendto(message, _WATCHDOG_ADDR)
    except OSError:
        pass


def learn_identity(conn: sqlite3.Connection, now: str,
                   identity: dict) -> list[str]:
    """Fill in a serial or asset the open epoch did not have yet.

    AN EPOCH THAT NEVER LEARNS ITS NAME KEEPS NONE FOR LIFE.

    identity_changed() compares only fields present on BOTH sides:

        if was_asset is not None and now_asset is not None and was_asset != now_asset

    so NULL -> 246 is not a change, no epoch opens, and nothing updated
    the one already open. The only UPDATE on machine_epochs sets
    ended_at.

    That is precisely the operator's commissioning path, 2026-11-15: "a
    ram cleared machine isn't open for gaming until asset number is
    filled and bill in, ticket out and ticket in tests are done." The
    epoch opens at the clear with both fields NULL, the technician types
    the asset in, and the epoch keeps NULL anyway -- for the rest of its
    life, not merely for the commissioning window. Every row of that
    cabinet's play is then attributed to a machine with no name, and
    _current_asset_number() returns 0, so --decline-aft-cashout silently
    skips every cashout on it.

    Filling the field in place is right, and opening a new epoch would be
    wrong: it is the same cabinet and the same accounting period, just
    now named, and a new epoch would cut the commissioning rows away
    from the play that follows. It is also what the server already does
    on its side -- it accepts a corrected serial or asset for an
    existing epoch on the next drain.

    Returns a description of each field learned, for the caller to log.
    Adds no new epoch reason, so the reason set stays as it was.
    """
    learned = []
    for column, key, label in (("serial_number", "serial_number", "serial"),
                               ("asset_number", "asset_number", "asset")):
        value = identity.get(key)
        if value in (None, "", 0):
            continue
        try:
            row = conn.execute(
                f"SELECT id, {column} FROM machine_epochs "
                "WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.Error:
            return learned
        if row is None or row[1] is not None:
            continue
        try:
            conn.execute(
                f"UPDATE machine_epochs SET {column} = ? WHERE id = ?",
                (value, row[0]))
        except sqlite3.Error:
            continue
        learned.append(f"{label} {value!r}")
    if learned:
        _safe_commit(conn, now)
    return learned


def identity_changed(previous: dict | None, current: dict) -> tuple[str, str] | None:
    """(kind, description) of what changed, or None.

    The two identifiers are not equivalent and must not be treated as one.
    But NOT for the reason this comment gave until 2026-11-05, which was that
    the serial is "burned into the machine and survives a RAM clear". IT IS
    NOT. On the cabinets this project works with, the serial is TYPED IN AT
    CONFIGURATION, during the RAM clear, exactly like the asset number. A
    technician can leave it blank or mistype it, and on this project's own lab
    machine one did -- which is what produced a ticket run refused for a
    serial mismatch, and which explains the cabinets that "do not report a
    serial" (the field is empty, not ignored per §4.4).

    The serial is still the better key, for a different reason: entered
    correctly it is a manufacturer number that is unique everywhere, while an
    asset number is unique only by house policy -- and §5a of the handover
    records a floor where that policy does not hold. So a different serial
    still means a different cabinet, and an asset that changes while the
    serial holds is still a reconfiguration. What changes is that neither
    identifier is self-verifying: both are only as good as the data entry, and
    a cleared machine can come back with a serial that is blank, mistyped, or
    somebody else's.

    WITH NO SERIAL ON EITHER SIDE THAT REASONING INVERTS, and this used to get
    it backwards. "The asset changed but the serial held" is only reassuring
    when there IS a serial holding. On a cabinet that reports none -- §4.4
    permits it, and the lab EGM does it -- the asset number is the only
    identity there is, and on these floors asset numbers are never reissued.
    So a different asset number with nothing anchoring it is the best
    available evidence of a DIFFERENT MACHINE, not of the same one
    reconfigured. Reporting it as a reconfiguration would quietly carry one
    cabinet's meter history onto another.

    Only fields BOTH readings carry are compared. A machine that stops
    answering 0x54 has not become a different machine, and treating a None as
    a change would open an epoch every time a poll was missed.
    """
    if not previous:
        return None
    was, now = usable_serial(previous), usable_serial(current)
    if was is not None and now is not None and was != now:
        return "machine_changed", f"serial_number {was!r} -> {now!r}"
    had_serial = was is not None or now is not None
    was_asset, now_asset = usable_asset(previous), usable_asset(current)
    if was_asset is not None and now_asset is not None and was_asset != now_asset:
        if had_serial:
            return "asset_changed", f"asset_number {was_asset!r} -> {now_asset!r}"
        return ("machine_changed",
                f"asset_number {was_asset!r} -> {now_asset!r} and neither "
                "reading carries a serial number, so the asset number is the "
                "only identity this cabinet has (§4.4) -- on these floors it "
                "is never reissued, so a different one is a different machine")
    return None


def looks_cleared(previous: dict | None, current: dict) -> tuple[bool, int, int]:
    """Whether the cumulative meters just went to zero en masse.

    Returns (verdict, how many fell to zero, how many were populated), so a
    caller can report the evidence rather than just the conclusion.
    """
    if not previous:
        return False, 0, 0
    populated = zeroed = 0
    for field in DECREASE_CHECK_FIELDS:
        was, now = previous.get(field), current.get(field)
        if was is None or not was > 0:
            continue
        populated += 1
        if now == 0:
            zeroed += 1
    if not populated:
        return False, 0, 0
    return zeroed >= max(5, populated * CLEAR_FRACTION), zeroed, populated


def load_persisted_meters(conn: sqlite3.Connection) -> dict | None:
    """The last reading this database holds, as a {field: value} dict.

    meters_current is one row by construction, so this is cheap and is the
    only memory a restarted gateway has of what the machine looked like
    before it stopped.
    """
    try:
        row = conn.execute(
            f"SELECT {', '.join(ALL_METER_FIELDS)} FROM meters_current "
            "WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return dict(zip(ALL_METER_FIELDS, row))


# Fields of interrogation_games worth comparing after exception 0x3C. Not all
# of them: game_name and paytable_name are labels, and a vendor is free to
# re-word one without changing anything that affects accounting.
GAME_CONFIG_FIELDS = ("denomination", "max_bet", "progressive_group",
                      "game_options", "paytable_id", "base_percentage")

# A change in any of these invalidates comparisons across it, so it opens a new
# epoch rather than only being noted.
#
# DENOMINATION is the one that matters and the reason this exists. SAS meters
# are counted in credits (or in cents, per LP 0xA0's meter_model), so a
# denomination change silently rescales every credit figure in the database:
# 1000 credits at $0.01 and 1000 credits at $0.25 are the same meter reading
# and twenty-four dollars apart. Without a boundary there is no way to know
# which rows mean which.
#
# PAYTABLE_ID and BASE_PERCENTAGE change what the machine is, for an auditor,
# even though they do not rescale a meter. Treated the same way: the epoch is
# cheap and a mislabelled window is not.
EPOCH_WORTHY_CONFIG_FIELDS = ("denomination", "paytable_id", "base_percentage")


def game_config_diff(conn: sqlite3.Connection, previous_id: int,
                     current_id: int) -> list[tuple[int, str, object, object]]:
    """What changed between two interrogations' game configurations.

    Returns (game_number, field, was, now) per difference. Games that appear
    or disappear are reported as a change on the fields they carry, because an
    operator enabling a game is exactly the kind of thing exception 0x3C
    announces.

    Only fields BOTH interrogations carry are compared: §4.4 lets a machine
    refuse LP 0x53 for a game, and a refusal is not a change.
    """
    def rows(interrogation_id):
        out = {}
        for row in conn.execute(
                f"SELECT game_number, {', '.join(GAME_CONFIG_FIELDS)} "
                "FROM interrogation_games WHERE interrogation_id = ?",
                (interrogation_id,)):
            out[row[0]] = dict(zip(GAME_CONFIG_FIELDS, row[1:]))
        return out

    was_games, now_games = rows(previous_id), rows(current_id)
    changes: list[tuple[int, str, object, object]] = []
    for game in sorted(set(was_games) | set(now_games)):
        was, now = was_games.get(game), now_games.get(game)
        if was is None:
            changes.append((game, "game", "absent", "present"))
            continue
        if now is None:
            changes.append((game, "game", "present", "absent"))
            continue
        for field in GAME_CONFIG_FIELDS:
            a, b = was.get(field), now.get(field)
            if a is not None and b is not None and a != b:
                changes.append((game, field, a, b))
    return changes


def open_epoch(conn, now: str, reason: str, identity: dict, detail: str) -> int:
    """Close the open epoch, start a new one, return its id."""
    conn.execute(
        "UPDATE machine_epochs SET ended_at = ? WHERE ended_at IS NULL", (now,))
    # THE NAME IS ONLY FRESH IF THERE IS A NAME. An epoch that opens with
    # both fields blank has confirmed nothing, so identity_read_at stays
    # NULL rather than recording the moment we failed to learn anything --
    # which is the whole point of the column.
    named = any(identity.get(f) is not None
                for f in ("serial_number", "asset_number"))
    cursor = conn.execute(
        "INSERT INTO machine_epochs (started_at, reason, serial_number, "
        "asset_number, sas_version, detail, identity_read_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (now, reason, identity.get("serial_number"), identity.get("asset_number"),
         identity.get("sas_version"), detail, now if named else None))
    return int(cursor.lastrowid)


def record_meter_capacities(conn: sqlite3.Connection, now: str,
                            epoch_id: int | None, sizes: dict) -> int:
    """Store what the machine declared each meter's capacity to be.

    Returns how many capacities were newly recorded. Once per (epoch,
    meter): a later sweep touches `last_seen_at` only, because a width is
    a property of the cabinet and not an event. `first_seen_at` therefore
    answers "since when have we known this", which is the question a
    reader correcting an old reading has.

    A SIZE OF ZERO IS NOT A CAPACITY. §7.21b uses size 0 to say the meter
    is unsupported, and `send_extended_meters` already drops those codes --
    but this guards it anyway, because a zero stored here would give a
    modulus of 1 and silently correct every reading to nothing.

    WITH NO EPOCH THERE IS NO ROW. The width belongs to a cabinet, and
    before the first epoch opens we cannot say which cabinet. Dropping it
    costs one sweep; the next one is at most IDENTITY_CHECK_CYCLES away and
    the sizes are re-declared on every sweep anyway.
    """
    if epoch_id is None or not sizes:
        return 0
    added = 0
    for code, bcd_bytes in sizes.items():
        try:
            size = int(bcd_bytes)
            meter_code = int(code)
        except (TypeError, ValueError):
            continue
        if size <= 0:
            continue
        try:
            cur = conn.execute(
                "INSERT INTO meter_capacities (epoch_id, meter_code, "
                "bcd_bytes, digits, first_seen_at, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                # A TOUCH MUST NOT CLEAR synced_at, and that is the whole
                # reason this clause names one column. Resetting it would
                # re-queue every capacity on every sweep -- a drain storm
                # for a value that cannot change -- and the server needs
                # the WIDTH, which it already has. `last_seen_at` is for a
                # reader here, not a fact to re-send.
                "ON CONFLICT (epoch_id, meter_code) DO UPDATE SET "
                "last_seen_at = excluded.last_seen_at",
                (epoch_id, meter_code, size, size * 2, now, now))
        except sqlite3.Error:
            continue
        # rowcount is 1 for both the insert and the update, so the count
        # comes from asking whether first_seen_at is this reading.
        if cur.rowcount:
            row = conn.execute(
                "SELECT first_seen_at FROM meter_capacities WHERE "
                "epoch_id = ? AND meter_code = ?",
                (epoch_id, meter_code)).fetchone()
            if row is not None and row[0] == now:
                added += 1
    return added


def meter_modulus(conn: sqlite3.Connection, epoch_id: int | None,
                  meter_code: int) -> int | None:
    """10 ** digits for this meter in this epoch, or None if undeclared.

    None means "do not correct", never "assume eight digits". A host
    correcting against an assumed 10 ** 8 is wrong on any meter the
    machine declared wider, which is the fault this table exists to
    prevent -- so the honest answer when the declaration is missing is no
    answer.

    READ THIS BEFORE WIRING IT INTO ANYTHING. Nothing calls this
    function, by design and not by neglect. This gateway corrects no
    rollover: it records the declared widths and drains them, and the
    remote reader corrects, reading `digits` out of the drained rows
    rather than through here. The operator has ruled that an UNDECLARED
    width is inferred from the reading before the drop, with a floor of
    eight digits, and corrected -- not refused. So the refusal above is
    this function's own contract for a caller that does not exist, and
    putting it in a correction path here would import a policy the
    operator has ruled against. Correct in one place or the other, never
    in both, and never with two different rules.
    """
    if epoch_id is None:
        return None
    try:
        row = conn.execute(
            "SELECT digits FROM meter_capacities WHERE epoch_id = ? AND "
            "meter_code = ?", (epoch_id, int(meter_code))).fetchone()
    except (sqlite3.Error, TypeError, ValueError):
        return None
    if row is None or not row[0]:
        return None
    return 10 ** int(row[0])


def current_epoch_id(conn: sqlite3.Connection) -> int | None:
    """The epoch open RIGHT NOW, from the table rather than from `state`.

    HIS RULE, 2026-12-03, relayed through the other agent and overruling a
    convention this author argued for the same day:

        "All tables should have the same current epoch numbers written into
         every raw that's being written. But this is also a new rule, old
         data might have them missing, some even don't have the column for
         the epoch."

    `state.epoch_id` is None until the run resolves its epoch, which is why
    42 of 46 interrogations in the lab record carry no epoch and all 41
    `first_connect` rows are among them. §43 argued the NULL was correct,
    because stamping the open epoch on the interrogation that DISCOVERS a
    machine change would label it with the epoch it is about to end.

    **He asked for the current epoch, and that reading is defensible on its
    own terms:** the row records something that happened WHILE that epoch
    was open, `machine_epochs` carries the change itself, and since
    2026-12-03 `identity_read_at` records separately whether the name was
    confirmed -- which is what the §43 objection was really about. So the
    stamp no longer has to carry the weight of asserting continuity.

    Same mechanism as `play_sessions.current_epoch`: the row with no
    `ended_at`. None only when no epoch exists at all, which is his own
    "old data might have them missing".
    """
    try:
        row = conn.execute(
            "SELECT id FROM machine_epochs WHERE ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else int(row[0])


def confirm_identity_read(conn: sqlite3.Connection, now: str,
                          identity: dict) -> bool:
    """Stamp the open epoch's name as RE-READ, if this read confirms it.

    Called only where a read actually named the cabinet. A read that named
    nothing must never refresh the claim -- that is the case the column
    exists for, and refreshing on a blank read would make a stale claim
    look fresh for ever.

    The read also has to AGREE. A contradicting read is a machine change
    and `maintain_epoch` opens an epoch for it; refreshing the old row's
    freshness on the way past would date a name that is about to be
    replaced.
    """
    named = any(identity.get(f) is not None
                for f in ("serial_number", "asset_number"))
    if not named:
        return False
    try:
        row = conn.execute(
            "SELECT id, serial_number, asset_number FROM machine_epochs "
            "WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return False
    if row is None:
        return False
    epoch_id, serial, asset = row
    read_serial = usable_serial(identity)
    read_asset = usable_asset(identity)
    if serial is not None and read_serial is not None and serial != read_serial:
        return False
    if asset is not None and read_asset is not None and int(asset) != read_asset:
        return False
    try:
        conn.execute(
            "UPDATE machine_epochs SET identity_read_at = ? WHERE id = ?",
            (now, epoch_id))
    except sqlite3.Error:
        return False
    return True


def identity_claim(conn: sqlite3.Connection) -> dict | None:
    """The open epoch's name and HOW OLD that name is. One read, for the
    server client.

    `stale` is the answer the caller usually wants: the name has not been
    confirmed since this run began, so nothing may be routed on it.
    """
    try:
        row = conn.execute(
            "SELECT id, serial_number, asset_number, started_at, "
            "identity_read_at FROM machine_epochs WHERE ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {"epoch_id": row[0], "serial_number": row[1],
            "asset_number": row[2], "epoch_started_at": row[3],
            "identity_read_at": row[4], "stale": row[4] is None}



def next_issue_seq(conn: sqlite3.Connection) -> int:
    """The next value for validation_pool.issue_seq.

    MAX over the WHOLE table -- revoked and assigned rows included. The
    counter must never go backwards: a revoke that reset it would make a
    freshly minted number sort AHEAD of an older one still sitting in the
    pool, which is the ordering bug this column exists to close.
    """
    row = conn.execute(
        "SELECT COALESCE(MAX(issue_seq), 0) FROM validation_pool").fetchone()
    return int(row[0] or 0) + 1


def backfill_issue_seq(conn: sqlite3.Connection) -> int:
    """Stamp issue_seq on rows that predate the column. Returns how many.

    IN THE ORDER THE POOL WAS ALREADY BEING CONSUMED -- oldest issue first,
    NULL issued_at last, validation_number only as a tiebreak -- which is
    exactly the ORDER BY the assignment used before this column existed. So
    adding the column changes nothing about which number goes out next: the
    lab's current pool keeps its order across the upgrade.

    The ordering is done here rather than in a window function inside the
    UPDATE on purpose. ROW_NUMBER() over the whole table restarts at 1, so
    the first time a LATER batch of NULL rows arrived it would mint
    sequences that collide with ones already handed out. Offsetting from
    MAX cannot, and it does not depend on how SQLite materializes a CTE
    whose own WHERE clause the same UPDATE is busy invalidating.
    """
    rows = conn.execute(
        "SELECT validation_number FROM validation_pool WHERE issue_seq IS NULL "
        "ORDER BY issued_at IS NULL, issued_at, validation_number").fetchall()
    if not rows:
        return 0
    base = conn.execute(
        "SELECT COALESCE(MAX(issue_seq), 0) FROM validation_pool").fetchone()[0]
    conn.executemany(
        "UPDATE validation_pool SET issue_seq = ? WHERE validation_number = ?",
        [(int(base or 0) + i, number) for i, (number,) in enumerate(rows, 1)])
    return len(rows)



def record_pool_fill(conn: sqlite3.Connection, now: str, *, source: str,
                     issued: int, revoked: int = 0,
                     pool_epoch: int | None = None,
                     batch_uuid: str | None = None) -> int:
    """Record a fill and return the pool size it left behind.

    Does NOT commit: a fill is part of the transaction that issued the
    numbers. A fills row without its numbers, or numbers without their fills
    row, would each be a lie about the same event.

    available_after is COUNTED, not computed from `issued`. The three paths
    that fill a pool do different things -- a replacement revokes first, a
    top-up does not, and a batch may arrive on a pool that already has rows
    -- and the count is the one answer that is right for all three.
    """
    available = conn.execute(
        "SELECT COUNT(*) FROM validation_pool WHERE status = 'available'"
    ).fetchone()[0]
    conn.execute(
        # A PYTHON VALUE HERE, NOT A SUBQUERY, and the difference matters.
        # `pool_replace` is a standalone tool that writes this table against
        # a gateway database it does not own, creating `pool_fills` on
        # demand and nothing else -- so a subquery naming `machine_epochs`
        # fails to prepare wherever that table is absent, and a pool refill
        # would die on a table it has no business needing.
        # `current_epoch_id` swallows that and answers None, which is the
        # honest reading: no epochs recorded, so no cabinet to name.
        "INSERT INTO pool_fills (filled_at, source, issued, revoked, "
        "available_after, pool_epoch, batch_uuid, epoch_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (now, source, int(issued), int(revoked), int(available),
         pool_epoch, batch_uuid, current_epoch_id(conn)))
    return int(available)


def pool_size_at_last_fill(conn: sqlite3.Connection) -> int | None:
    """The pool size the last recorded fill left behind, or None.

    None is NOT zero and must not be rendered as one. It means no fill has
    been recorded on this database -- a pool seeded before pool_fills
    existed, or hand-inserted rows -- so the pool's intended size is
    genuinely unknown and 20% of it is not a number anyone should quote.
    """
    try:
        row = conn.execute("SELECT available_after FROM pool_fills "
                           "ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    return int(row[0])


def pool_low_water(conn: sqlite3.Connection, floor: int) -> tuple[int, str]:
    """The live low-water mark, and a phrase saying where it came from.

    Returns (threshold, why). `why` is for the alert text: an operator
    reading "below 40" needs to know whether that is 20% of a 200-number
    pool or a floor standing in for a pool size nobody recorded.
    """
    size = pool_size_at_last_fill(conn)
    if size is None:
        return floor, (f"--pool-depth-alert floor {floor}; no fill recorded "
                       "on this database, so there is no pool size to take "
                       f"{POOL_LOW_WATER_FRACTION:.0%} of")
    scaled = int(size * POOL_LOW_WATER_FRACTION)
    if scaled > floor:
        return scaled, (f"{POOL_LOW_WATER_FRACTION:.0%} of the {size} this "
                        "pool held after its last fill")
    return floor, (f"--pool-depth-alert floor {floor}; "
                   f"{POOL_LOW_WATER_FRACTION:.0%} of the last fill's {size} "
                   f"would be {scaled}, too few to act on")


def migrate_c7_verdicts(conn: sqlite3.Connection) -> None:
    """Rebuild c7_verdicts when its key changed, and SAY SO.

    WHY THIS EXISTS, and it is a mistake worth not repeating. On
    2026-11-29 sas_version was added to the key and the schema string
    was edited -- but `CREATE TABLE IF NOT EXISTS` is a NO-OP on a table
    that already exists, so every floor database kept the two-column
    version. The INSERT then named a column that was not there, the
    SELECT filtered on one that was not there, and BOTH were swallowed
    by the `except sqlite3.Error: pass` those helpers carry on purpose.

    The feature stopped existing and said nothing. The operator found it
    the only way left: "why didn't it give already verified?"

    A silent except is right for a diagnostic write that must never
    become the fault it is recording. It is wrong for a schema that
    moved underneath it, and the answer is to make the schema move
    properly rather than to make the except louder.

    DROP AND RECREATE, not ALTER. This table is a CACHE of a fact the
    gateway can re-derive in one verification, and the old rows cannot
    answer the new question -- nobody recorded which firmware they were
    measured on, so keeping them would mean restoring a verdict that may
    belong to a reflashed cabinet. One re-verification per cabinet is
    the honest price.
    """
    try:
        columns = {row[1] for row in
                   conn.execute("PRAGMA table_info(c7_verdicts)")}
    except sqlite3.Error:
        return
    if not columns or "sas_version" in columns:
        return
    conn.execute("DROP TABLE c7_verdicts")
    conn.executescript(SCHEMA)
    conn.commit()
    print("migrated: c7_verdicts rebuilt with sas_version in the key. Any "
          "stored verdict is gone -- the old rows did not record which "
          "firmware they were measured on, so each cabinet earns one "
          "fresh verification.")


def migrate_epoch_columns(conn: sqlite3.Connection) -> None:
    """Add epoch_id to meter tables created before epochs existed.

    CREATE TABLE IF NOT EXISTS is a no-op on a table that already exists, so
    a database from an earlier run keeps its old shape and every INSERT naming
    epoch_id fails. Soak databases are the point of this tool and are days
    long; silently refusing to open them, or quietly dropping their history,
    would both be worse than a one-line ALTER.

    Existing rows get NULL, which is correct and honest: those readings were
    taken before continuity was tracked, so which epoch they belong to is
    genuinely unknown rather than epoch 1.
    """
    # `credit_samples` joined them on 2026-12-03, for the measured reason in
    # its column comment: `credit_now()` prefers this gauge to C-7's, so a
    # sample taken on the cabinet that was just wheeled out is answered as
    # the new one's balance. Nothing else about the table changes, and
    # ALTER TABLE ADD COLUMN is metadata only -- measured at 1.5 ms and 0
    # bytes against a 400,000-row table, which matters on a 2 GB card.
    # `stream_gaps` and `machine_events` joined on 2026-12-06, and those two
    # before the other ten because they are the ones the other agent's
    # reader actually places BY TIME: a gap flagging a segment (§12.9) and
    # `assign-range` anchoring a hand-cut range to an event. The rest of
    # their list is read through the ledger rows instead, or not at all.
    for table in ("meters_current", "meters_history", "credit_samples",
                  "stream_gaps", "machine_events"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if columns and "epoch_id" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN epoch_id INTEGER")
            print(f"migrated: added epoch_id to {table} "
                  "(existing rows keep NULL -- they predate epoch tracking)")
        # BOTH TABLES, in this order, so a migrated database ends up with the
        # same column order as a fresh one and latest_c7_meters pairs the
        # same columns on either. Existing rows keep NULL, which reads as
        # "never sent" -- correct, because they never were, and the drain
        # will pick them up on its first pass rather than skipping history
        # that predates the column.
        if (table not in ("credit_samples", "stream_gaps", "machine_events")
                and columns and "synced_at" not in columns):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN synced_at TEXT")
            print(f"migrated: added synced_at to {table} "
                  "(existing rows keep NULL -- they have never been sent)")
    # Same reasoning for the RTE payload column: a database from a run before
    # --rte existed keeps its old machine_events shape, and every insert
    # naming rte_fields would fail on it.
    # THE MACHINE-LEVEL CONFIGURATION COLUMNS, added 2026-12-02 for the
    # LP 0x1F read. Same reasoning as every migration above: a soak
    # database is days long, CREATE TABLE IF NOT EXISTS is a no-op on it,
    # and the INSERT naming these columns would fail on every
    # interrogation. Existing rows keep NULL, which reads as "never
    # asked" -- exactly true, because nothing asked before today.
    # meter_capacities GAINED AN id AND A synced_at ON 2026-12-04, hours
    # after it was created, because without them the drain never took it and
    # the server never saw a declared width. SQLite cannot ALTER a table
    # into having a rowid primary key, so a database carrying the first
    # shape is rebuilt rather than migrated.
    #
    # DROPPING THE ROWS IS SAFE HERE AND ALMOST NOWHERE ELSE: every width is
    # re-declared by the machine on every C-7 sweep, so the table refills
    # within one cycle. Nothing was on hardware between the two shapes
    # either. If that stops being true, this needs a real migration.
    try:
        cols = {row[1] for row in conn.execute(
            "PRAGMA table_info(meter_capacities)")}
    except sqlite3.Error:
        cols = set()
    if cols and not {"id", "synced_at"} <= cols:
        conn.execute("DROP TABLE meter_capacities")
        # AND RECREATE IT, which the first version of this forgot. The
        # startup path runs executescript(SCHEMA) BEFORE this function, so
        # `CREATE TABLE IF NOT EXISTS` had already been a no-op on the old
        # shape -- dropping here and stopping left the table GONE, and a
        # test caught it. Re-running SCHEMA is safe precisely because every
        # statement in it is IF NOT EXISTS: it creates this one and touches
        # nothing else.
        conn.executescript(SCHEMA)
        print("migrated: rebuilt meter_capacities with an id and a "
              "synced_at so the drain can take it (the machine re-declares "
              "every width on the next C-7 sweep)")

    # THE IDENTITY CLAIM'S AGE, added 2026-12-03 on the operator's
    # authorisation after the other agent found that a gateway moved onto a
    # cabinet which gives no serial and no asset goes on claiming the
    # previous one. Existing rows keep NULL, which reads as "never
    # confirmed" -- and that is the honest answer for a row written before
    # anything recorded the read, not a reason to backfill a freshness we
    # cannot vouch for. A running gateway re-stamps it on its next
    # successful identity read, which is at most IDENTITY_CHECK_CYCLES away
    # and immediately on the first cycle of a run.
    # THE SIX MONEY AND TICKET TABLES, 2026-12-03, on his ruling: "yes my
    # rule should still be applied to those tables, because it replaces a
    # guess with a recorded fact." Existing rows keep NULL, and NULL is not
    # a gap to be filled later -- the server places such a row by time, as
    # it always has, and only a row written from here on carries the fact.
    # ALTER TABLE ADD COLUMN is metadata only, which is what makes this
    # affordable on a 2 GB card against a soak database that is days long.
    # THE EIGHT DIAGNOSTIC TABLES joined on 2026-12-03 as well, on his
    # "do stage two as well". Same metadata-only ALTER, same NULL for rows
    # that predate it. Lower value than the money six by his own ranking,
    # and the reason to do them anyway is that a diagnostic read against
    # the wrong cabinet is how a false conclusion gets drawn.
    for table in ("handpay_queue", "ticket_in_events",
                  "ticket_in_completions", "aft_transfer_completions",
                  "validation_pool", "ticket_out_history",
                  "poll_errors", "poller_lifecycle", "pool_fills",
                  "rte_framing", "interrogation_games", "play_lockout",
                  "lab_auto_actions", "sas_link_status"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if columns and "epoch_id" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN epoch_id INTEGER")
            print(f"migrated: added epoch_id to {table} "
                  "(existing rows keep NULL -- which cabinet wrote them is "
                  "genuinely unknown, and the server still places those by "
                  "time)")

    columns = {row[1] for row in conn.execute(
        "PRAGMA table_info(machine_epochs)")}
    if columns and "identity_read_at" not in columns:
        conn.execute(
            "ALTER TABLE machine_epochs ADD COLUMN identity_read_at TEXT")
        print("migrated: added identity_read_at to machine_epochs "
              "(existing rows keep NULL -- the name was never confirmed by "
              "a recorded read, so the server must treat it as no claim "
              "until the next read)")

    columns = {row[1] for row in conn.execute(
        "PRAGMA table_info(interrogations)")}
    for column, kind in (("accounting_denomination", "INTEGER"),
                         ("machine_max_bet", "INTEGER"),
                         ("machine_game_id", "TEXT"),
                         ("machine_paytable_id", "TEXT")):
        if columns and column not in columns:
            conn.execute(
                f"ALTER TABLE interrogations ADD COLUMN {column} {kind}")
            print(f"migrated: added {column} to interrogations "
                  f"(existing rows keep NULL -- LP 0x1F was not read "
                  f"before 2026-12-02)")

    columns = {row[1] for row in conn.execute("PRAGMA table_info(ticket_in_events)")}
    if columns and "authority_decision" not in columns:
        conn.execute("ALTER TABLE ticket_in_events ADD COLUMN authority_decision TEXT")
        print("migrated: added authority_decision to ticket_in_events "
              "(existing rows keep NULL -- nothing answered them)")
    # THE DIAGNOSTIC TABLES A HEADLESS GATEWAY CANNOT SHIP WITHOUT.
    # Added 2026-11-16. Both existed for runs before this, and on those
    # databases every row predates the column and reads as never sent --
    # which is exactly true, so the drain picks the backlog up on its first
    # pass rather than skipping the history that predates the column.
    for table in ("interrogations", "poller_lifecycle"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if columns and "synced_at" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN synced_at TEXT")
            print(f"migrated: added synced_at to {table} "
                  "(existing rows keep NULL -- they have never been sent, "
                  "and now they can be)")
    # THE LAST FOUR TABLES WITH NOTHING BOUNDING THEM. Added 2026-11-18 on
    # the operator's decision that every table which CAN be drained and
    # pruned should be. Until a table has a synced_at the acknowledge-then-
    # delete rule of §6.4 has nothing to attach to, so no retention window
    # can ever apply to it however much it holds -- poll_errors has already
    # reached 1,302 rows in an hour once (handover §1).
    #
    # Existing rows keep NULL, which is exactly true: they have never been
    # sent. The drain therefore picks the whole backlog up on its first
    # pass rather than skipping the history that predates the column.
    #
    # NOT GIVEN ONE, and each for its own reason: meters_current and
    # sas_link_status are single rows replaced in place, so there is nothing
    # to prune; validation_pool has no id and holds the numbers a ticket is
    # printed with; interrogation_games belongs to its parent row rather
    # than to a window; machine_epochs must keep every epoch to place a
    # late row.
    for table in ("credit_samples", "poll_errors", "pool_fills",
                  "host_requests"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if columns and "synced_at" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN synced_at TEXT")
            print(f"migrated: added synced_at to {table} "
                  "(existing rows keep NULL -- they have never been sent, "
                  "and now they can be, and be pruned at 720h after)")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(machine_events)")}
    if columns and "rte_fields" not in columns:
        conn.execute("ALTER TABLE machine_events ADD COLUMN rte_fields TEXT")
        print("migrated: added rte_fields to machine_events "
              "(existing rows keep NULL -- they predate real time events)")
    # issue_seq, unlike the columns above, must NOT stay NULL: the
    # assignment orders by it, and a NULL would sort to the end and strand
    # the lab's existing pool behind every number minted after the upgrade.
    # So this one is backfilled, in the order the pool was already being
    # consumed. gateway/db.py adds the same column -- either process may run
    # first, and a legacy soak database may see neither pool_replace.py nor
    # the gateway before the poller opens it.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(host_requests)")}
    if columns and "request_json" not in columns:
        conn.execute("ALTER TABLE host_requests ADD COLUMN request_json TEXT")
        print("migrated: added request_json to host_requests "
              "(existing rows keep NULL -- WfA pulls never needed it)")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(validation_pool)")}
    if columns and "issue_seq" not in columns:
        conn.execute("ALTER TABLE validation_pool ADD COLUMN issue_seq INTEGER")
        stamped = backfill_issue_seq(conn)
        print(f"migrated: added issue_seq to validation_pool ({stamped} "
              "existing rows stamped in their current issue order)")
    conn.commit()


# WHERE THE POLLER ASKS FOR ITS HOSTNAME TO BE CHANGED, and it is a FILE
# rather than a call, for the reason the release path exists: this process is
# unprivileged and must stay that way. `hostnamectl` needs root; a sudoers
# entry with the name as an argument is an option-injection surface on a
# floor box. So the poller writes what it wants, a root `.path` unit notices,
# and `deploy/apply_hostname.py` validates the name again before applying it.
# One fixed action, nothing from this file but a string that has to pass the
# same rule twice.
HOSTNAME_REQUEST = Path("/var/lib/nimasas/poller/hostname/request.json")

# How many times to ask for the SAME name before giving up on it. Three,
# because the only reasons a request fails are permanent ones -- no unit
# enabled, no `hostnamectl`, a read-only /etc -- and none of them is fixed
# by asking a fourth time. Reset as soon as the live name matches.
HOSTNAME_ATTEMPTS = 3


def desired_hostname(identity: dict) -> str | None:
    """The hostname this cabinet's ASSET NUMBER asks for, or None.

    **THE ASSET AND NOTHING ELSE.** `gateway_hostname` falls back to the
    serial and then the MAC, and this deliberately uses neither: those
    fallbacks are for COMMISSIONING, where a human is standing at the box
    and an unnamed gateway needs some name. A running poller is the
    opposite situation, and passing them here was a bug -- measured
    2026-12-06, in the exact case the operator asked about:

        a RAM CLEAR WIPES THE TYPED ASSET NUMBER and the serial often
        survives it, so a commissioned `RamSys000246` was renamed after
        its own cabinet's serial -- a different name for the same box --
        the moment that cabinet was cleared.

    His rule, and it is the right one: *"if already assigned gateway's egm
    has a ram clear, gateway will know that there's a ram clear on the egm
    and won't need to change the hostname"*, and the MAC name is only for
    *"gateways that still didn't get the asset number"* -- which is a
    commissioning state, not a polling one.

    So: an asset gives a name, and ANYTHING ELSE KEEPS THE NAME THE BOX
    HAS. That also covers a cabinet part-way through a boot, which can
    answer the serial poll before the asset is readable -- an EGM takes
    minutes to come up after a power loss, and none of those minutes may
    rename anything.
    """
    if not isinstance(identity, dict):
        # `state.identity` is None before the first read and a dict after,
        # but a caller is not the place to find out: an AttributeError here
        # would escape, and this function's whole contract is that a
        # rename never costs a cycle. Caught by its own test.
        return None
    try:
        # No `serial=` and no `mac=`: see above. If this ever grows one,
        # test_a_RAM_CLEAR_does_not_rename_a_commissioned_gateway fails.
        return gateway_hostname(HOSTNAME_PREFIX,
                                asset=identity.get("asset_number"))
    except (ValueError, TypeError, AttributeError):
        return None


def note_hostname(state, now: str,
                  path: Path | None = None,
                  current: str | None = None) -> str | None:
    """Ask for a rename when the asset number says this box has a new name.

    Called ONCE PER CYCLE with whatever identity the epoch bookkeeping last
    read, which is why it is idempotent: it compares against the live
    hostname and writes nothing when they agree. A swap and a retyped asset
    number both land here, because both change `asset_number` and both are
    exactly when the name on the switch page has gone stale.

    **NO REBOOT, AND NO RESTART.** `hostnamectl set-hostname` takes effect
    at once for every process started after it, and nothing in this project
    reads the hostname for correctness -- `client_id` is derived from the
    MAC and the HMAC key is bound to `client_id`, not to the name. What a
    reboot would buy is a fresh DHCP announcement, and a reboot on a live
    cabinet to refresh a LABEL is a self-inflicted outage: it stops the
    polling this gateway exists to do. The new name reaches the switch at
    the next lease renewal instead.

    **IT GIVES UP AFTER `HOSTNAME_ATTEMPTS` TRIES AT THE SAME NAME**, and
    the other agent found the reason on review (2026-12-06): the applier
    removes the request BEFORE acting, so one request is one attempt -- but
    nothing stopped the next cycle writing another. If `hostnamectl` ever
    fails, or is missing, the live name never changes, so this would ask
    again two seconds later and for ever: a unit start every cycle and a
    journal full of the same failure. A cosmetic feature must not become a
    loop. The unit carries a systemd rate limit as well, so neither side
    depends on the other to stop.

    Returns the name requested, or None. Never raises: a rename is cosmetic
    and must not cost a cycle.
    """
    want = desired_hostname(state.identity or {})
    if not want:
        return None
    try:
        live = current if current is not None else socket.gethostname()
    except OSError:
        return None
    if live == want:
        # It worked, or it was already right. Forget the attempts so a
        # LATER change to the same name starts with a fresh budget.
        try:
            getattr(state, "hostname_attempts", {}).pop(want, None)
        except AttributeError:
            pass
        return None
    tried = getattr(state, "hostname_attempts", None)
    if tried is None:
        tried = {}
        try:
            state.hostname_attempts = tried
        except AttributeError:
            pass                    # a caller with no room for it; no budget
    seen = tried.get(want, 0)
    if seen >= HOSTNAME_ATTEMPTS:
        return None                 # said once below, then silent
    tried[want] = seen + 1
    if tried[want] == HOSTNAME_ATTEMPTS:
        print(f"[{now}] hostname: asked for {want} {HOSTNAME_ATTEMPTS} times "
              f"and this box is still {live}. Not asking again -- check "
              "`systemctl status nimasas-hostname.service`. Polling is "
              "unaffected; only the name on the switch page is wrong.")
    target = path or HOSTNAME_REQUEST
    try:
        if target.exists():
            # A request already waiting for the same name is not a second
            # request. The applier removes it whatever the outcome, so a
            # file that is still here means the unit has not run yet.
            try:
                if json.loads(target.read_text()).get("hostname") == want:
                    return None
            except (ValueError, OSError):
                pass            # unreadable: overwrite it below
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(
            {"hostname": want, "was": live, "at": now,
             "asset_number": (state.identity or {}).get("asset_number"),
             "serial_number": (state.identity or {}).get("serial_number")},
            sort_keys=True))
    except OSError:
        # No image layout here (the lab gateway is a home-directory
        # checkout), or no permission. Not a fault, and not worth a line
        # every cycle.
        return None
    print(f"[{now}] hostname: asked for {want} (was {live}); "
          "nimasas-hostname.path applies it, no reboot")
    return want


def maintain_epoch(conn, client, state, values: dict, now: str) -> None:
    """Keep state.epoch_id pointing at the right epoch, opening a new one when
    the machine's history has demonstrably broken. Never raises, never exits.
    """
    if state.epoch_id is None:
        # First cycle of this run. Adopt the open epoch if the database has
        # one -- a restarted gateway polling the same machine has not had a
        # discontinuity, and inventing one on every restart would bury the
        # real ones among the noise.
        row = conn.execute(
            "SELECT id, serial_number, asset_number, sas_version FROM machine_epochs "
            "WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
        identity = read_identity(client)
        state.identity = identity
        state.cycles_since_identity = 0
        if row is None:
            state.epoch_id = open_epoch(
                conn, now, "first_seen", identity,
                "first run against this database")
            print(f"[{now}] epoch {state.epoch_id} opened (first_seen): "
                  f"serial {identity.get('serial_number')} "
                  f"asset {identity.get('asset_number')}")
            return
        previous = {"serial_number": row[1], "asset_number": row[2],
                    "sas_version": row[3]}
        state.epoch_id = int(row[0])
        changed = identity_changed(previous, identity)

        # A clear or a swap that happened while the gateway was STOPPED is the
        # case in-memory state cannot see: last_meters is None on the first
        # cycle, so nothing has fallen and nothing looks cleared. The last
        # persisted reading is the baseline that closes that gap -- without it,
        # powering a machine down, clearing it, and starting the gateway again
        # files the new machine's meters under the old machine's history.
        persisted = load_persisted_meters(conn)
        cleared, zeroed, populated = looks_cleared(persisted, values)

        if changed and changed[0] == "machine_changed":
            state.epoch_id = open_epoch(
                conn, now, "machine_changed", identity, f"on restart, {changed[1]}")
            print(f"[{now}] MACHINE CHANGED while stopped: {changed[1]}")
            print(f"[{now}] epoch {state.epoch_id} opened (machine_changed). "
                  "New HMAC/registration keys are the CMS's to issue; polling "
                  "continues meanwhile.")
        elif cleared:
            # Same cabinet, meters gone. A RAM clear also wipes the operator's
            # asset number, so an asset that changed alongside this is evidence
            # FOR a clear, not evidence of a swap.
            detail = (f"{zeroed} of {populated} populated cumulative meters "
                      "zeroed while the gateway was stopped")
            if changed:
                detail += f"; {changed[1]} (a RAM clear wipes the asset number)"
            state.epoch_id = open_epoch(conn, now, "ram_clear", identity, detail)
            # A RAM CLEAR DOES NOT FORFEIT THE TABLE C-7 VERDICT, and this
            # called forget_c7_verdict() here until the operator asked
            # why it should: "the machine's c7 is still reliable, because
            # it is proven to give c7 correctly". The verification
            # measures the FIRMWARE's meter reporting; a clear zeroes the
            # values and leaves that alone. See the c7_verdicts schema
            # comment -- sas_version is in the key, so a reflash during
            # the same service visit still earns a fresh verdict.
            # The machine queues its meter-reset announcement in a NON-VOLATILE
            # buffer (§2.2.1), so a clear performed while the gateway was
            # stopped is still waiting to be drained when it starts. Both
            # detectors then fire for the SAME event: the meter comparison on
            # the first cycle, the announcement on the next, and two epochs are
            # opened for one clear. Observed on hardware -- epochs 2 and 3,
            # eleven seconds apart, both ram_clear, both real.
            #
            # The announcement is evidence FOR the clear just recorded, not a
            # second one, so it is consumed here.
            if state.clear_announced_at:
                print(f"[{now}] (the machine's own meter-reset announcement from "
                      f"{state.clear_announced_at} refers to this same clear, "
                      "and is not a second one)")
                state.clear_announced_at = None
            print(f"[{now}] RAM CLEAR while stopped: {detail}")
            print(f"[{now}] epoch {state.epoch_id} opened (ram_clear). Polling "
                  "continues; nothing before this reconciles against anything "
                  "after.")
        elif changed:
            # Asset number changed with the meters intact: a reconfiguration,
            # not a discontinuity. Still an epoch, because AFT transfers quote
            # the asset number and the CMS has re-registration to do -- the
            # detail says plainly that the meter history is unbroken.
            state.epoch_id = open_epoch(
                conn, now, "asset_changed", identity,
                f"on restart, {changed[1]}; meters are CONTINUOUS across this")
            print(f"[{now}] ASSET NUMBER CHANGED while stopped: {changed[1]}")
            print(f"[{now}] epoch {state.epoch_id} opened (asset_changed). "
                  "Meters are continuous; AFT re-registration is the CMS's.")
        return

    state.cycles_since_identity += 1

    # The machine said it cleared its own meters. Nothing here is better
    # evidence than that, so it is acted on at once rather than waiting for
    # three cycles of a heuristic to agree with it.
    if state.clear_announced_at:
        announced = state.clear_announced_at
        state.clear_announced_at = None
        state.clear_candidate_cycles = 0
        state.clear_first_seen_at = None
        state.clear_baseline = None
        identity = read_identity(client)
        state.identity = identity
        state.cycles_since_identity = 0
        state.epoch_id = open_epoch(
            conn, now, "ram_clear", identity,
            f"announced by the machine at {announced} "
            f"(exception {', '.join(f'0x{c:02X}' for c in sorted(CLEAR_ANNOUNCED_BY))} "
            "are meter-reset announcements)")
        state.burst_remaining = max(state.burst_remaining, CLEAR_CONFIRM_CYCLES)
        print(f"[{now}] RAM CLEAR announced by the machine at {announced}.")
        print(f"[{now}] epoch {state.epoch_id} opened (ram_clear). Polling "
              "continues; nothing before this reconciles against anything after.")
        return

    # While a clear is pending, every confirmation is measured against the
    # pre-clear baseline, so "still zero" keeps counting as evidence.
    baseline = state.clear_baseline if state.clear_candidate_cycles else state.last_meters
    cleared, zeroed, populated = looks_cleared(baseline, values)

    # Identity is read on a slow schedule, and immediately whenever the meters
    # look cleared -- a RAM clear and a machine swap are indistinguishable in
    # the meters, and only the identity tells them apart.
    forced = state.force_identity_check
    if cleared or forced or state.cycles_since_identity >= IDENTITY_CHECK_CYCLES:
        identity = read_identity(client)
        state.cycles_since_identity = 0
        if forced:
            # A cabinet that answered NOTHING has not been identified, and
            # letting a silent machine consume the one check a cable swap
            # gets would be worse than not forcing it at all. Ask again next
            # cycle, up to FORCE_IDENTITY_MAX_ATTEMPTS.
            named = any(identity.get(f) is not None
                        for f in ("serial_number", "asset_number"))
            attempts = state.force_identity_attempts
            if named or state.force_identity_attempts >= FORCE_IDENTITY_MAX_ATTEMPTS:
                state.force_identity_check = False
                state.force_identity_attempts = 0
                if not named:
                    print(f"[{now}] the cabinet did not identify itself in "
                          f"{FORCE_IDENTITY_MAX_ATTEMPTS} cycles after the "
                          "link came back. Whatever is on this cable is "
                          "being logged under the open epoch.")
                    # AND THE NAME IS NOW A STALE CLAIM, SAID OUT LOUD.
                    #
                    # Nothing here is cleared: the epoch keeps its serial
                    # and asset, because they are still the best guess and
                    # erasing them would lose the commissioning path
                    # learn_identity exists for. What does NOT happen is
                    # the refresh -- identity_read_at keeps the moment the
                    # name was last actually confirmed, so the server can
                    # see that this claim predates the link recovery and
                    # refuse to route an AFT push on it.
                    claim = identity_claim(conn)
                    if claim is not None:
                        print(f"[{now}] the open epoch still claims serial "
                              f"{claim['serial_number']}, asset "
                              f"{claim['asset_number']}, last CONFIRMED "
                              f"{claim['identity_read_at'] or 'never'}. "
                              "That claim is now older than the link "
                              "recovery, so the server should treat it as "
                              "no claim rather than route anything on it.")
                else:
                    # SAY THAT IT RAN, AND WHAT IT FOUND.
                    #
                    # This path used to clear in silence. The forced check
                    # exists because of the operator's 2026-11-15 rule --
                    # "after a sas disconnect, and reconnect, identity check
                    # must become a standard. Without the need of waiting
                    # identity check cycle" -- and on a SHORT gap it is the
                    # only thing that runs: under --comms-gap-seconds (30s)
                    # there is no full interrogation to leave a row behind.
                    #
                    # So on the one path that matters most, a successful
                    # check produced no log line, no table row and no
                    # observable difference from not having run at all.
                    # Asked to verify it by pulling the cable for five
                    # seconds, the operator would have seen "link restored"
                    # and nothing else, and could not have told a working
                    # check from a missing one. Added 2026-11-17.
                    #
                    # A MACHINE CHANGE IS NOT ANNOUNCED HERE. maintain_epoch
                    # raises it, with an epoch, which is the record that
                    # matters; this line reports only what the cabinet just
                    # said about itself.
                    print(f"[{now}] identity re-read after the link came "
                          f"back (attempt {attempts + 1} of "
                          f"{FORCE_IDENTITY_MAX_ATTEMPTS}): serial "
                          f"{identity.get('serial_number')}, asset "
                          f"{identity.get('asset_number')}. A different "
                          "cabinet from here on raises its own epoch.")
            else:
                state.force_identity_attempts += 1
        for gained in learn_identity(conn, now, identity):
            print(f"[{now}] epoch {state.epoch_id} learned its {gained} "
                  f"(it opened without one). Same cabinet, same epoch -- "
                  f"a name arriving late is not a machine change.")
        # THE CLAIM'S AGE. Only a read that NAMED the cabinet refreshes it,
        # and only if it agrees with the open epoch -- see
        # confirm_identity_read. A blank read leaves the claim stale, which
        # is exactly the signal the server needs when a gateway has been
        # moved onto a cabinet that will not say what it is.
        confirm_identity_read(conn, now, identity)
        changed = identity_changed(state.identity, identity)
        # A READ THAT NAMED NOTHING MUST NOT ERASE WHAT WE KNEW.
        #
        # identity_changed() only compares fields present on BOTH sides, so
        # an unreadable identity is correctly not a machine change. But
        # overwriting state.identity with that empty read ALSO destroys the
        # previous cabinet's name, and the next read -- the one where the
        # machine finally answers -- then has nothing to compare against and
        # cannot see the swap either. One silent cycle was enough to blind
        # the detector permanently.
        #
        # Found by the retry added for the cable-swap case on 2026-11-16: a
        # cabinet that stays silent for one cycle and then reports a
        # DIFFERENT serial opened no epoch at all.
        if any(identity.get(f) is not None
               for f in ("serial_number", "asset_number", "sas_version")):
            state.identity = identity
        if changed and changed[0] == "machine_changed":
            state.clear_candidate_cycles = 0
            state.clear_first_seen_at = None
            state.clear_baseline = None
            state.epoch_id = open_epoch(
                conn, now, "machine_changed", identity, changed[1])
            state.burst_remaining = max(state.burst_remaining, 5)
            print(f"[{now}] MACHINE CHANGED: {changed[1]}")
            print(f"[{now}] epoch {state.epoch_id} opened (machine_changed). "
                  "Polling continues; the CMS owns re-keying and reconciliation.")
            return
        if changed and not cleared:
            # Asset reconfigured mid-run with the meters intact.
            state.epoch_id = open_epoch(
                conn, now, "asset_changed", identity,
                f"{changed[1]}; meters are CONTINUOUS across this")
            print(f"[{now}] ASSET NUMBER CHANGED: {changed[1]}")
            print(f"[{now}] epoch {state.epoch_id} opened (asset_changed). "
                  "Meters are continuous; AFT re-registration is the CMS's.")
            return

    if not cleared:
        if state.clear_candidate_cycles:
            # The meters came back. That was a bad read, not a clear, and
            # saying so matters: it is the evidence that the confirmation
            # requirement earned its keep.
            print(f"[{now}] meters recovered after "
                  f"{state.clear_candidate_cycles} zeroed cycle(s) -- a read "
                  "fault, not a RAM clear. No epoch opened.")
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, "meter_continuity", "TransientZeroes",
                 f"{state.clear_candidate_cycles} cycle(s) read as zeroed, "
                 "then recovered",
                 current_epoch_id(conn)))
        state.clear_candidate_cycles = 0
        state.clear_first_seen_at = None
        state.clear_baseline = None
        return

    if not state.clear_candidate_cycles:
        state.clear_baseline = state.last_meters
    state.clear_candidate_cycles += 1
    state.burst_remaining = max(state.burst_remaining, CLEAR_CONFIRM_CYCLES)
    if state.clear_first_seen_at is None:
        state.clear_first_seen_at = now

    if state.clear_candidate_cycles < CLEAR_CONFIRM_CYCLES:
        print(f"[{now}] {zeroed}/{populated} cumulative meters read as zero "
              f"({state.clear_candidate_cycles}/{CLEAR_CONFIRM_CYCLES}) -- not "
              "declaring a RAM clear until it is confirmed.")
        return

    detail = (f"{zeroed} of {populated} populated cumulative meters zeroed, "
              f"confirmed over {CLEAR_CONFIRM_CYCLES} cycles; first seen "
              f"{state.clear_first_seen_at}")
    state.epoch_id = open_epoch(conn, now, "ram_clear", state.identity or {}, detail)
    # A RAM CLEAR DOES NOT FORFEIT THE TABLE C-7 VERDICT, and this
    # called forget_c7_verdict() here until the operator asked
    # why it should: "the machine's c7 is still reliable, because
    # it is proven to give c7 correctly". The verification
    # measures the FIRMWARE's meter reporting; a clear zeroes the
    # values and leaves that alone. See the c7_verdicts schema
    # comment -- sas_version is in the key, so a reflash during
    # the same service visit still earns a fresh verdict.
    state.clear_candidate_cycles = 0
    state.clear_first_seen_at = None
    state.clear_baseline = None
    print(f"[{now}] RAM CLEAR confirmed: {detail}")
    print(f"[{now}] epoch {state.epoch_id} opened (ram_clear). Polling "
          "continues; nothing before this reconciles against anything after.")


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# Enter drain mode at this fraction of the pacing budget, leave at the
# lower one. Hysteresis, because a threshold with no gap oscillates: one
# busy cycle would defer the sweep, the quiet cycle that follows would
# resume it, and the sweep would never finish while play stayed near the
# line.
# §2.2.1 guarantees AT LEAST 20 elements. This cabinet was measured at 67
# (handover §2.2.1 work), and the floor figure is what a FLOOR design must
# use -- but the warning below is about THIS cabinet, so it uses what this
# cabinet was measured to hold. examples/queue_safety.py (not mirrored)
# carries the same
# constant for the same reason and reports both.
MEASURED_LAB_QUEUE_DEPTH = 67

# §2.2.1's own announcement that the queue overran and the oldest entries
# are gone. The cabinet raising this is the only direct report of loss a
# host ever gets; everything else is inference.
BUFFER_OVERFLOW_EXCEPTION = 0x70

# §12.2: under real time events the rate "can be increased to 40 ms in
# order to better approximate real time", and Table 7.14e bit 0 is where a
# machine advertises that it supports it. This is the floor -- never below.
SAS_FAST_POLL_INTERVAL_S = 0.04

DRAIN_ENTER_FRACTION = 0.50
DRAIN_LEAVE_FRACTION = 0.30


def _set_poll_interval(client, seconds: float) -> bool:
    """Change the transport's §2.3.3 pacing floor, if there is one to change.

    Written through the transport because that is where pacing is enforced
    on every message -- the same place the headroom figure reads it from.
    A copy held anywhere else could drift from the one actually in force.
    """
    transport = getattr(client, "transport", None)
    if transport is None or not hasattr(transport, "_min_poll_interval"):
        return False
    transport._min_poll_interval = seconds
    return True


def _apply_drain_poll_rate(client, state: "PollState", now: str, *,
                           want_fast: bool,
                           fast_interval: float = SAS_FAST_POLL_INTERVAL_S,
                           fallback_interval: float = 0.0) -> None:
    """Poll faster while draining, and ONLY while draining.

    The operator's instruction, 2026-11-09: "Normal polling will be 300ms
    and under drain priority; it will be set to max_polling_rate. But only
    during drain priority, it will be set back to 300ms as soon as drain
    priority is off."

    WHY IT IS WORTH DOING, and why it is not simply "poll faster". One
    poll drains exactly one event, so the drain ceiling is 1 /
    poll_interval. At 300 ms that is 3.3 events/s against the 11.5/s a
    button burst produced on this cabinet -- a race that cannot be won, and
    the queue only decides how many seconds before loss starts. At 40 ms it
    is 25/s, which EXCEEDS the burst, so the queue drains back to empty and
    nothing is lost. The faster rate buys retention, not just latency, and
    this project's own 2026-11-02 note said otherwise (handover §31).

    THREE THINGS IT WILL NOT DO.

    It will not poll a machine that has not said it can. Table 7.14e bit 0
    is read during interrogation and cached on the state; None means the
    question was never answered, and None is not yes.

    It will not go below 40 ms. §12.2 names that number; this project has
    already polled at 14 ms once and recorded it as a bug.

    It will not stay fast. The rate goes back the moment drain priority
    ends, and the teardown restores it as well, so a run that dies mid-burst
    does not hand the next tool a cabinet it has been hammering.
    """
    if want_fast == state.fast_poll_active:
        return
    if want_fast:
        advertised = state.fast_poll_supported is True
        if advertised:
            interval = max(fast_interval, SAS_FAST_POLL_INTERVAL_S)
        elif fallback_interval and fallback_interval > 0:
            # THE OPERATOR'S CALL, 2026-11-09: "If a cabinet doesn't
            # advertise; we can still try 100ms during drain priority."
            #
            # Not advertising is not a refusal -- §4.4 lets a machine ignore
            # a long poll it does not implement, so an old cabinet that
            # never answered LP 0xA0 has said nothing either way. A rate
            # between the §2.3.3 floor and §12.2's 40 ms is a middle
            # position: still faster than the conservative reading, still
            # well short of what the advertised machines get.
            interval = max(fallback_interval, SAS_FAST_POLL_INTERVAL_S)
            if not state.fast_poll_fallback_announced:
                state.fast_poll_fallback_announced = True
                print(f"[{now}] the machine has NOT advertised Table 7.14e "
                      f"bit 0 (40 ms). Using the fallback "
                      f"{interval:.3f}s while draining rather than the "
                      f"advertised rate — set --drain-fast-poll-fallback 0 "
                      f"to stay at {state.normal_poll_interval:.3f}s.")
        else:
            if not state.fast_poll_fallback_announced:
                state.fast_poll_fallback_announced = True
                print(f"[{now}] fast polling NOT used: the machine has not "
                      f"advertised Table 7.14e bit 0 (40 ms support) and no "
                      f"fallback is configured. Staying at "
                      f"{state.normal_poll_interval:.3f}s.")
            return
        if _set_poll_interval(client, interval):
            state.fast_poll_active = True
            why = ("the machine advertises 40 ms in LP 0xA0"
                   if advertised else "fallback: the machine never said")
            print(f"[{now}] poll rate {state.normal_poll_interval:.3f}s -> "
                  f"{interval:.3f}s for the duration of drain priority "
                  f"(§12.2; {why}). Drain ceiling {1/interval:.0f}/s "
                  f"instead of {1/state.normal_poll_interval:.1f}/s.")
    else:
        if _set_poll_interval(client, state.normal_poll_interval):
            state.fast_poll_active = False
            print(f"[{now}] poll rate back to "
                  f"{state.normal_poll_interval:.3f}s (drain priority off).")


# HOW MANY PRE-EMPTIONS OF ONE LONG POLL MEAN "THE QUEUE IS BURSTING".
#
# The rate probe (_live_drain_probe) cannot answer this. It has a 5-second
# floor, and for a good reason -- one event in the first 50 ms reads as
# 20/s and would abandon every sweep. But a burst that arrives at the TOP
# of a sweep is inside that floor, and that is exactly where the measured
# one landed: 2026-11-16T21:59:02, send_meters_10_through_15, the first
# poll of the cycle, 24 pre-emptions and 9.617 s before anything engaged.
#
# Consecutive pre-emptions of a SINGLE long poll are not a rate and need
# no floor. Each one means the cabinet had an event queued and chose to
# deliver it instead of answering (§12.3), so N in a row is N events the
# cabinet was holding during one exchange.
#
# THE FIRST VALUE HERE WAS 3 AND IT WAS WRONG. The reasoning was: this
# cabinet reports 0.93 events/s against a 5.0/s budget, so under one
# event per poll, so three in a row is abnormal. That conflates the
# AVERAGE RATE with ARRIVAL CLUMPING, and events do not arrive evenly.
#
# Measured on the cabinet, 2026-11-16, over 2666 inter-event gaps:
#
#     under 50 ms                        1450
#     50-200 ms (stacks on one poll)      674   <- 80% cumulative
#     200 ms - 1 s                        167
#     over 1 s                            375   <- clump boundaries
#
# 80% of events arrive within one poll interval of the one before, and
# 2291 events fall inside 375 clumps: a MEAN CLUMP OF 7.1 EVENTS. One
# spin is a game start, several reel stops, a game end and a train of
# 0x71/0x72 lamp toggles, all inside a few hundred milliseconds. At 200
# ms pacing they stack onto one long poll.
#
# So 3 fires on an ORDINARY SPIN. The operator saw it within minutes:
# "although there's no burst, drain priority is kicking in" -- toggling
# every 30-60 s with nothing happening, 57 abandoned
# send_meters_10_through_15 reads in twelve minutes, and the Table C-7
# sweep starved to 10 readings against 134 core ones.
#
# 12 is twice the measured mean clump and half of max_requeue's 24. It is
# PROVISIONAL: --drain-burst-preemptions exists so it can be tuned
# against a cabinet rather than argued about.
#
# Operator, 2026-11-16, setting the priority this serves:
#
#   "ticket out is the first priority, nothing else is more important,
#    then next priority is to get customer bets correctly, their win/loss
#    should be accurate (2 spins lost in 3 minute button burst isn't a
#    problem at all), then if there's enough headroom; only then c7 or
#    meter polling ... in other words, drain priority must start
#    immediately"
#
# A meter read abandoned here costs nothing permanent: the meters are
# cumulative and the next sweep reads them in full. An undrained event is
# gone. See HANDOVER §14q for the A/B measurement that set this at 3
# rather than at 24.
DRAIN_BURST_PREEMPTIONS = 12


def _never_give_up() -> bool:
    """The default: finish the sweep whatever happens, as it always did."""
    return False


def _count_nothing() -> None:
    """The default pre-emption counter: count nowhere.

    _poll_all_meters() does NOT take a PollState and must not start to.
    It is the one function in this file that can be called with a bare
    fake client and no run behind it, which is why the meter tests are
    cheap. The counting the live drain probe needs is therefore injected
    as a callable from the one place that HAS the state, and absent one
    the sweep still runs -- it just cannot see pre-empted events, which
    is exactly where this tool was before 2026-11-16.
    """
    return None


def _live_drain_probe(state: "PollState", started: float, *,
                      monotonic_fn=time.monotonic,
                      min_seconds: float = 5.0,
                      enter: float = DRAIN_ENTER_FRACTION,
                      on_fire=None, on_probe_fire=None):
    """Abandon the rest of the optional sweep WHILE it is running.

    WHY MID-SWEEP AND NOT NEXT CYCLE. The first hardware run of drain
    priority, 2026-11-08T23:51, measured 74% of the pacing budget and then
    ran the full 56.9-second sweep anyway, because the decision was taken
    from the PREVIOUS cycle's rate. Drain mode engaged 59 seconds later,
    by which time the burst was over.

    A 59-second reaction to a ten-second event is no reaction at all. The
    operator's customers mash for a few seconds; the thing being defended
    against is shorter than one cycle, so the decision has to live inside
    the cycle.

    `min_seconds` exists because a rate over a fraction of a second is
    noise: one event in the first 50 ms reads as 20/s and would abandon
    every sweep on this cabinet.
    """
    def probe() -> bool:
        elapsed = monotonic_fn() - started
        if elapsed < min_seconds:
            return False
        capacity = state.baseline_capacity or state.last_capacity
        if not capacity:
            return False
        # BOTH COUNTERS. A pre-empted long poll collects a real event per
        # reissue and none of them pass through the heartbeat, so measuring
        # events_seen_live alone reads a saturated channel as a silent one.
        seen = state.events_seen_live + state.preempted_events_live
        if (seen / elapsed) < enter * capacity:
            return False
        # FIRE EVERYTHING AT ONCE, not just the sweep.
        #
        # The operator, 2026-11-09, reading a table of mine: "Isn't it
        # supposed to start faster polling immediately?" It was not. The
        # probe abandoned the optional polls mid-sweep but left the poll
        # RATE alone, because the rate was flipped at the top of a cycle
        # from state.draining -- which this probe does not set until the
        # next one. So a burst caught mid-sweep got the short sweep at once
        # and the fast rate a cycle later, which is the whole latency the
        # probe exists to remove, reintroduced one layer down.
        #
        # Setting state.draining here also makes the inter-cycle gap drain
        # instead of sleep, which was subject to the same lag.
        if not state.draining:
            state.draining = True
            # SAY SO. The cycle-top transition print compares `draining`
            # against `state.draining`, and this has just set the second
            # one -- so by the next cycle they agree and the ON line never
            # prints. The OFF line still does, when the burst ends.
            #
            # Operator, 2026-11-12, reading a burst that lost 13 buffers:
            # "drain priority didn't start for more than 15 seconds during
            # button burst. Actually i am not sure if it ever started but
            # here it says 'drain priority OFF'". It had started -- here,
            # mid-sweep, which is the path that exists precisely because
            # the cycle-top one is too slow. The feature worked and the
            # log said nothing, so the only evidence it ran was the line
            # announcing it had stopped.
            #
            # Same class as the bugs this file keeps finding: something
            # that happened, rendered as nothing. Worse than useless here,
            # because it reads as the opposite of what occurred.
            if on_probe_fire is not None:
                # REPORT THE NUMBER THE DECISION USED, and its parts.
                #
                # This line read `state.events_seen_live / elapsed` --
                # the heartbeat count ALONE -- while the test three lines
                # above fired on events_seen_live + preempted_events_live.
                # So the log announced a rate LOWER than the one it had
                # just acted on, and the gap was exactly the pre-emptions
                # the counter was added to see on 2026-11-16.
                #
                # Operator, 2026-11-17, reading six of these: "should we
                # move the threshold of drain priority trigger just a
                # little bit higher?" The lines he was reading said 1.29
                # to 1.79 events/s against a 5.0/s budget -- 26% to 36%,
                # apparently firing far under the 50% enter fraction and
                # looking over-eager. It was not: the real rate was at or
                # above 2.5/s every time. He would have tuned a threshold
                # against a number that was never the one in force.
                #
                # Same class as the bug the comment above this one
                # describes, and introduced by the fix for it: the
                # counter went into the DECISION and not into the
                # REPORT. A measurement that disagrees with the act it
                # describes is worse than no measurement.
                on_probe_fire(seen / elapsed, elapsed,
                              state.events_seen_live,
                              state.preempted_events_live)
            if on_fire is not None:
                on_fire()
        return True
    return probe


def _restricted_ticket_note(values: dict) -> str:
    """The restricted ticket meters, for the cycle line, when non-zero.

    RESTRICTED MONEY MOVES, AND THE CYCLE LINE SHOWED IT AS NOTHING.

    Operator, 2026-11-26: "restricted credits can leave the machine only by
    playable ticket out (or aft restricted credit out)" -- general EGM
    behaviour, and he was explicit that it is not a statement about this
    configuration. What restricted credit cannot do is leave as CASHABLE.

    ON THIS GATEWAY THAT MAKES IT NARROWER STILL. We ship
    --decline-aft-cashout, which refuses the AFT host cashout (0x6A) and
    forces the ticket path -- three of them were declined in burst arm D3
    before the validation request. So of the two exits restricted credit
    has in the protocol, our configuration closes one: **the playable
    ticket out is the only way restricted money leaves this machine**, and
    ticket_out_restricted_cents is the sole meter that witnesses it.

    The cycle line printed only the cashable pair. So an operator building
    playable tickets -- push restricted by AFT, cash out, take the ticket,
    which is what this cabinet did all evening -- watched 116.26 leave at
    22:01:56 and saw `ticket_out_cashable_cents` flat. The money moved, the
    only exit it had was used, and the one line a human reads said nothing.

    NON-ZERO GATED on purpose. A cashable-only floor machine never holds
    restricted credit; adding two permanently-zero fields to every cycle
    line on every gateway to serve the lab would make the line harder to
    read for the many to help the few. A machine that has never seen
    restricted money prints exactly what it printed before.

    Same class as §15o and §15p: an instrument rendering a real event as a
    non-event. Three times in one week, in three fields of the same line.
    """
    r_in = values.get("ticket_in_restricted_cents") or 0
    r_out = values.get("ticket_out_restricted_cents") or 0
    if not (r_in or r_out):
        return ""
    return (f" ticket_in_restricted_cents={r_in}"
            f" ticket_out_restricted_cents={r_out}")


def _event_window(state: "PollState", now_mono: float,
                  fallback: float) -> float:
    """Seconds since the event counters were last zeroed.

    The window `state.events_this_cycle` was accumulated over, so that the
    rate built from it divides matched quantities. See
    PollState.events_window_mono for the measurement this corrects and
    what the mismatch cost.

    TAKES A TIMESTAMP, NOT A CLOCK. Every caller has just read the clock
    to close its own sweep, and that read is the right instant: it is the
    one stored as the next window's start, so consecutive windows abut
    exactly instead of leaving the reporting work in neither. Reading
    again here would also have made poll_and_log() call monotonic_fn()
    once more per cycle, which the scripted-clock tests detect as a
    StopIteration -- a real signal that the cycle's timing had changed
    shape, not a test artefact to work around.

    `fallback` is used only before the first reset has happened -- the
    very first cycle of a run, and any caller (a test) that never set the
    anchor. Passing the sweep duration there keeps the old behaviour for
    that one cycle rather than dividing by the time since the epoch.
    """
    if not state.events_window_mono:
        return fallback
    return max(now_mono - state.events_window_mono, 0.0)


def _should_drain(state: "PollState", enter: float = DRAIN_ENTER_FRACTION,
                  leave: float = DRAIN_LEAVE_FRACTION) -> bool:
    """Is the cabinet out-running the room the sweep leaves for collecting?

    THE ARITHMETIC THIS EXISTS FOR. One poll drains exactly one event --
    a general poll returns one Table 12.5 message, a pre-empted long poll
    returns one event instead of its reply -- and §2.3.3 caps any
    conforming host at one poll per 200 ms. So 5 events/s is the ceiling
    for ANY SAS host, and nothing can change that.

    What an implementation controls is how much of its own budget it
    spends on draining. Measured 2026-11-08 under a deliberate button
    burst: 170 exchanges in one 60-second sweep, of which only 97 were
    general polls. **A long poll that is not pre-empted drains nothing**,
    so 43% of the slots did no draining at all -- 1.6 events/s collected
    against a 3.3/s budget, while the cabinet produced 11.51/s. Six game
    starts were lost and the cabinet raised 24 buffer overflows.

    Deferring the optional sweeps turns those wasted slots into drains.
    It cannot beat the protocol ceiling; it roughly triples how close we
    get to it, which is the difference between losing a real customer's
    bets after seven seconds of mashing and after eleven.

    The operator authorised the trade explicitly, 2026-11-08: "suspending
    meter sweep is something I can exchange with accurate customer result
    reading." Meters are cumulative, so a deferred sweep loses nothing;
    an event is gone for good.
    """
    capacity = state.baseline_capacity or state.last_capacity
    if not capacity:
        return state.draining
    used = state.last_event_rate / capacity
    if state.draining:
        return used > leave
    return used >= enter


def _drain_sleep(client, conn, state: "PollState", seconds: float, *,
                 rte: bool, monotonic_fn=time.monotonic,
                 sleep_fn=time.sleep, now_fn=utc_now) -> int:
    """Spend the gap between cycles collecting events instead of sleeping.

    An ordinary cycle ends with `time.sleep(interval)`, which is correct
    when nothing is happening and exactly wrong when the cabinet is
    flooding: the queue keeps filling and nothing drains. Under drain
    priority the wait becomes general polls instead, paced by the
    transport's own §2.3.3 floor.

    SOURCE LABEL: these are filed as 'rte-heartbeat', which is what they
    are -- a general poll issued outside the meter sweep to keep the
    queue short. A new label would be more descriptive and would also be
    SILENTLY DROPPED by rte_reconcile.py's RTE_SOURCES whitelist, which
    has already happened once on this project ("'rte-heartbeat' was
    missing here for exactly one run"). How much drain mode collected is
    reported in the cycle line and counted in state.drain_cycles, which
    needs no new label.

    Returns the number of events collected, for that line.
    """
    if seconds <= 0:
        return 0
    if not state.draining:
        sleep_fn(seconds)
        return 0

    deadline = monotonic_fn() + seconds
    drained = 0
    while monotonic_fn() < deadline:
        try:
            if rte:
                event = client.general_poll_rte()
                code = None if event is None else int(event.code)
                fields = (event.fields or None) if event is not None else None
            else:
                code, fields = client.general_poll(), None
        except SASError:
            # A dead link is the cycle's own problem to diagnose and
            # report; this is best-effort draining, exactly like the
            # heartbeat. Fall back to waiting out the rest.
            remaining = deadline - monotonic_fn()
            if remaining > 0:
                sleep_fn(remaining)
            break
        if code is None or code == ExceptionCode.NONE:
            # Queue empty. Stop polling a quiet machine at full rate --
            # that is pacing budget spent for nothing, and §2.3.3's floor
            # is a minimum interval, not a target.
            remaining = deadline - monotonic_fn()
            if remaining > 0:
                sleep_fn(remaining)
            break
        _dispatch_exception(client, conn, now_fn(), code, state=state,
                            source="rte-heartbeat" if rte else "heartbeat",
                            fields=fields)
        drained += 1
    return drained


def _record_lifecycle(conn, event: str, reason: str | None) -> None:
    """Write one row saying this run started or stopped, and why.

    Deliberately never raises: a failure to record WHY a run ended must not
    become the reason it ends. A bare except is right here and nowhere
    else in this file.
    """
    try:
        conn.execute(
            "INSERT INTO poller_lifecycle (at, event, reason, pid, argv, "
            "epoch_id) VALUES (?, ?, ?, ?, ?, " "(SELECT id FROM machine_epochs WHERE ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1)" ")",
            (utc_now(), event, reason, os.getpid(), " ".join(sys.argv[1:])))
        conn.commit()
    except Exception as e:  # noqa: BLE001 - see docstring
        print(f"WARNING: could not record lifecycle '{event}': "
              f"{type(e).__name__}: {e}", file=sys.stderr)


def _record_poll_error(conn, now: str, poll_name: str, error_type: str,
                       message: str) -> None:
    """File one poll_errors row, and never let the filing be the failure.

    The inline form of this -- execute, _safe_commit, swallow
    sqlite3.Error -- appears all over this module, and every copy exists
    because a diagnostic that raises while recording a fault turns one
    problem into two. `conn` may be None on the paths that run before a
    database is open.
    """
    if conn is None:
        return
    try:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, poll_name, error_type, message,
             current_epoch_id(conn)))
        _safe_commit(conn, now)
    except sqlite3.Error:
        pass


def _safe_commit(conn: sqlite3.Connection, now: str) -> bool:
    """Commit, or print a loud, impossible-to-miss fault to stderr and
    return False rather than raising or failing silently. A commit
    failure here is almost always SQLITE_FULL — the partition holding
    the database file is out of space, most likely during an extended
    network outage with nothing draining this data. Per this project's
    own Technical v3 §5.9: "If the event-write path does not handle
    this explicitly, the gateway silently stops buffering and the
    original no-buffer defect is back. This must fail loudly." This
    never deletes anything to make room — see the module docstring.
    """
    try:
        conn.commit()
        return True
    except sqlite3.OperationalError as e:
        print(
            f"[{now}] FAULT: database write failed ({e}) — most likely the partition "
            "holding the database file is full. This row was not saved. This tool will "
            "never delete existing rows to make room; free space on the partition or "
            "move the database file.",
            file=sys.stderr,
        )
        return False


def _db_file_size_bytes(conn: sqlite3.Connection) -> int | None:
    """Best-effort size, in bytes, of the main database file backing
    ``conn`` — or None if it can't be determined (an in-memory database,
    used throughout this project's own test suite, has no file to size).
    """
    try:
        for _seq, name, file in conn.execute("PRAGMA database_list"):
            if name == "main" and file:
                return os.path.getsize(file)
    except (sqlite3.Error, OSError):
        pass
    return None


def _is_empty_ticket_out_record(record: EnhancedValidationInfo) -> bool:
    """Per §15.10: "If no unread records are in the buffer, all fields in
    the long poll 4D response will be zero" — same for an unused/invalid
    buffer index. Checked on three fields together rather than just
    validation_number, since a genuinely-zero value in any single field
    is far more plausible than all three being zero at once.
    """
    return record.validation_number == 0 and record.amount_cents == 0 and record.ticket_number == 0


def _insert_ticket_out_record(conn: sqlite3.Connection, record: EnhancedValidationInfo,
                              captured_at: str, *, recovered: bool = False,
                              values: dict | None = None) -> None:
    cur = conn.execute(
        "INSERT OR IGNORE INTO ticket_out_history "
        "(captured_at, buffer_index, validation_type, ticket_date, ticket_time, validation_number, "
        " amount_cents, ticket_number, validation_system_id, expiration, pool_id, epoch_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            captured_at,
            record.index_number,
            record.validation_type,
            record.date,
            record.time,
            record.validation_number,
            record.amount_cents,
            record.ticket_number,
            record.validation_system_id,
            record.expiration,
            record.pool_id,
            # STAMPED AT FIRST SIGHT ONLY. INSERT OR IGNORE skips a row this
            # database already holds, so a re-read of the 31-slot buffer
            # never restamps -- the rule his lab test settled.
            current_epoch_id(conn),
        ),
    )
    # THE MONEY LEDGER, and ONLY IF THE ROW WAS ACTUALLY
    # INSERTED. This is INSERT OR IGNORE because the 31-slot buffer is
    # re-read on every drain and on recovery, so without the rowcount
    # test every re-read would ledger the same ticket again -- doubling
    # the money AND advancing the segment past a boundary that never
    # happened. Fable's suggestion 3.
    #
    # The validation number is the reference, so the UNIQUE index is a
    # second line of defence behind this one.
    #
    # `recovered` marks a ticket that arrived after the fact: its
    # occurred_at is the ticket's own time, but the snapshot and
    # segment_seq are NOW, so the row is true about the money and wrong
    # about where the boundary sits.
    if cur.rowcount:
        import play_sessions
        play_sessions.record_movement(
            conn, movement="ticket_out",
            amount_cents=record.amount_cents, occurred_at=captured_at,
            values=values,
            reference=f"vn:{record.validation_number}",
            origin=(play_sessions.ORIGIN_RECOVERED if recovered
                    else "ticket_out_history"))
    _safe_commit(conn, captured_at)


def backfill_ticket_out_history(client, conn: sqlite3.Connection, *, now_fn=utc_now) -> int:
    """Read every buffer position (1-31, the spec's maximum — §15.6) once,
    non-destructively (indexed reads don't mark anything as read), so
    ticket_out_history starts with whatever the machine is already
    holding rather than only what happens from here forward. Safe to call
    more than once — inserts are deduplicated. Returns the number of new
    rows found.
    """
    now = now_fn()
    found = 0
    consecutive_timeouts = 0
    for index in range(1, 32):
        try:
            record = client.send_enhanced_validation_information(function_code=index)
        except SASTimeoutError as e:
            # A machine with no printer has no ticket-out buffer to read, so
            # it ignores every index (section 4.4). On the first EGT Premier
            # tested that was 31 timeouts at every startup -- about 31
            # seconds of it, and 31 poll_errors rows that then dominated the
            # soak report's failure count and hid a real cluster elsewhere.
            #
            # If index 1 and 2 are silent, 3 through 31 will be too: this is
            # a feature the machine does not have, not a buffer that happens
            # to start empty. Record it once and stop.
            consecutive_timeouts += 1
            if consecutive_timeouts == 1:
                conn.execute(
                    "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                    "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                    (now, "send_enhanced_validation_information(backfill)", type(e).__name__,
                     f"{e} -- no response at buffer index {index}",
                     current_epoch_id(conn)),
                )
                _safe_commit(conn, now)
            if consecutive_timeouts >= 2:
                print(f"[{now}] ticket-out backfill: no response at indices 1-{index}; this "
                      f"machine has no readable ticket-out buffer (no printer configured). "
                      f"Skipping the remaining {31 - index} indices.")
                break
            continue
        except SASError as e:
            # Not a timeout: a checksum or framing fault is a real problem
            # whatever the machine supports, and worth a row of its own.
            consecutive_timeouts = 0
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, "send_enhanced_validation_information(backfill)", type(e).__name__, str(e),
                 current_epoch_id(conn)),
            )
            _safe_commit(conn, now)
            continue
        consecutive_timeouts = 0
        if _is_empty_ticket_out_record(record):
            continue
        before = conn.total_changes
        _insert_ticket_out_record(conn, record, now, recovered=True)
        if conn.total_changes > before:
            found += 1
    return found


def _drain_ticket_out_history(client, conn: sqlite3.Connection, now: str) -> None:
    """Called on exception 0x3D/0x3E: read every currently-unread
    ticket-out record (function code 0x00 — "next unread, mark as read")
    until the buffer reports empty. Unlike the startup backfill, this
    drains the FIFO "unread" pointer rather than reading by absolute
    index, which is what lets it see every new record even if several
    tickets printed between poll cycles.
    """
    for _ in range(31):  # hard cap — the buffer can never hold more than this
        try:
            record = client.send_enhanced_validation_information(function_code=0x00)
        except SASError as e:
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, "send_enhanced_validation_information(drain)", type(e).__name__, str(e),
                 current_epoch_id(conn)),
            )
            _safe_commit(conn, now)
            return
        if _is_empty_ticket_out_record(record):
            return
        _insert_ticket_out_record(conn, record, now)
        print(f"[{now}] ticket-out captured: validation_number={record.validation_number} amount_cents={record.amount_cents}")


def seed_validation_pool(
    conn: sqlite3.Connection,
    target_available: int,
    *,
    validation_system_id: int = DEFAULT_VALIDATION_SYSTEM_ID,
    random_fn=random.getrandbits,
    now_fn=utc_now,
) -> int:
    """Top up validation_pool to at least ``target_available`` 'available'
    rows, generating random 16-digit numbers (not real server-issued
    ones — see the module docstring). Safe to call every run: it only
    adds what's missing, and a random collision with an existing number
    just retries. Returns how many rows were actually added.

    Each new row's ``issued_at`` is set to ``now_fn()`` — this lab
    stand-in's equivalent of a real server recording when it minted a
    batch, which _pool_age_hours() reads to back the pool-age check
    (Decisions Annex D-16).
    """
    if target_available <= 0:
        return 0
    now = now_fn()
    existing = conn.execute("SELECT COUNT(*) FROM validation_pool WHERE status = 'available'").fetchone()[0]
    added = 0
    # Minting order IS issue order. The candidates are random, so with no
    # issue_seq the assignment would fall back to validation_number and hand
    # them out in numeric order -- the one order §11.2 forbids.
    base_seq = next_issue_seq(conn) - 1
    while existing + added < target_available:
        candidate = random_fn(53) % 10**16
        try:
            conn.execute(
                "INSERT INTO validation_pool (validation_number, "
                "validation_system_id, status, issued_at, issue_seq, epoch_id) "
                "VALUES (?, ?, 'available', ?, ?, ?)",
                (candidate, validation_system_id, now, base_seq + added + 1,
                 current_epoch_id(conn)),
            )
        except sqlite3.IntegrityError:
            continue  # collided with an existing validation_number (primary key) — try another
        added += 1
    if added:
        # Before the commit: the fills row and the numbers it describes are
        # one event. Recorded even in the lab, because the depth alert's
        # denominator comes from here and a lab pool with no fills row
        # would silently fall back to the floor.
        record_pool_fill(conn, now, source="poller-seed", issued=added)
    _safe_commit(conn, now)
    return added


# How long an 'assigned' validation number may still be considered in flight.
# Section 15.12's own clocks are in seconds -- ten from insertion to long poll
# 70, thirty to long poll 71 -- and a cashout that has not produced a ticket
# in two minutes is not going to.
IN_FLIGHT_WINDOW_S = 120


def _iso_seconds_ago(now: str, seconds: int) -> str:
    """``now`` minus ``seconds``, as the same ISO text the rows are stored
    with, so the comparison is a plain string comparison on a sortable format.
    A malformed timestamp returns something that matches nothing rather than
    raising: a bad clock must not take the poll loop down.
    """
    try:
        parsed = datetime.datetime.fromisoformat(now)
    except ValueError:
        return "9999-12-31T23:59:59+00:00"
    return (parsed - datetime.timedelta(seconds=seconds)).isoformat()


def _handle_cashout_request(client, conn: sqlite3.Connection, now: str) -> None:
    """Called on exception 0x57 (system validation request): read the
    pending cashout amount (LP 57), take the next available number from
    validation_pool, and answer with it (LP 58) — the gateway-local
    cashout-validation flow described in the module docstring (§5.4).
    """
    try:
        info = client.send_pending_cashout_info()
    except SASError as e:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "send_pending_cashout_info", type(e).__name__, str(e),
             current_epoch_id(conn)),
        )
        _safe_commit(conn, now)
        return
    if info.cashout_type == 0x80:
        return  # "not waiting for system validation" (Table 15.7b) — the exception fired, but the race is over

    # A machine reissues exception 57 until the host answers in a way it
    # accepts, so one cashout produces several. Answering each with a FRESH
    # number burns the pool and, worse, marks numbers 'assigned' that never
    # reach paper: one real ticket on the bench consumed six numbers, five of
    # them phantom issues that a CMS reconciling issued-against-printed would
    # have to explain. Section 15.8 expects the same answer within the same
    # cashout -- "a long poll 58 that specifies a valid validation number must
    # be preceded by a valid long poll 57 within the same cashout" -- so the
    # correct behaviour is idempotent, not sequential.
    #
    # An 'assigned' number that has not yet appeared in ticket_out_history is
    # one still in flight. During the reissue burst that is exactly the state,
    # because the ticket-out record is only drained after the ticket prints.
    # Bounded in time, because "assigned but not yet printed" is only a
    # reliable in-flight signal for the seconds a cashout actually takes. Any
    # number that never reached paper -- a cashout the player abandoned, a
    # ticket the machine refused, or the five phantoms the pre-fix handler
    # burned on a single cashout -- stays 'assigned' and absent from
    # ticket_out_history for good. Without a window, the next cashout for a
    # matching amount would be answered with one of those stale numbers, which
    # is the old defect wearing the fix's clothes.
    in_flight = conn.execute(
        "SELECT validation_number, validation_system_id, assigned_amount_cents "
        "FROM validation_pool WHERE status = 'assigned' AND validation_number "
        "NOT IN (SELECT validation_number FROM ticket_out_history) "
        "AND assigned_at >= ? "
        "ORDER BY assigned_at DESC LIMIT 1",
        (_iso_seconds_ago(now, IN_FLIGHT_WINDOW_S),)
    ).fetchone()
    if in_flight is not None and in_flight[2] == info.amount_cents:
        try:
            status = client.send_validation_number(
                validation_system_id=in_flight[1], validation_number=in_flight[0])
        except SASError as e:
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, "send_validation_number", type(e).__name__, str(e),
                 current_epoch_id(conn)))
            _safe_commit(conn, now)
            return
        print(f"[{now}] cashout re-answered with the SAME number "
              f"{in_flight[0]} (reissued 0x57 for the same "
              f"{info.amount_cents} cashout; no new number consumed)")
        return

    # OLDEST ISSUED FIRST, by AGE, not by number.
    #
    # Operator, 2026-11-10: "ORDER BY validation_number isn't a correct
    # approach, because we always look at the age of the validation number.
    # So for the lab it's not a problem, but for the floor it definitely
    # needs to be ordered by the age of the validation numbers and oldest
    # must be issued."
    #
    # Spec V2 §7.1 says only "the next available number" and does not fix the
    # order, so this is the decision that settles it. Number order and issue
    # order coincide only while every batch happens to be minted ascending;
    # a second validation system id, a gap-fill or a re-mint breaks that, and
    # the failure is silent -- a newer number handed out while an older one
    # ages in the pool, which is the opposite of what the ticket's own
    # validity window wants.
    #
    # NULLS LAST, deliberately, for both keys. A NULL issued_at is a
    # hand-inserted number with no batch info (see the pool-age check) -- its
    # age is UNKNOWN, and unknown is not evidence of being oldest. SQLite's
    # plain ORDER BY sorts NULLs FIRST, which would hand out the one number
    # whose age nobody can vouch for, first.
    #
    # issue_seq LEADS, because issued_at TIES. Every row of one top-up or one
    # server batch carries the same timestamp to the second, so issued_at
    # alone falls through to validation_number -- numeric order, scoped to a
    # batch, which is the one order §11.2 forbids. issue_seq is the order the
    # numbers were actually issued in, per gateway, and it cannot tie.
    # issued_at and validation_number stay behind it as the fallback for a
    # row no migration has reached yet.
    #
    # That is why the old ordering was never wrong in the LAB --
    # --seed-validation-pool stamps one issued_at and mints ascending, so
    # numeric order and issue order coincided -- and would have been wrong on
    # the floor, where the server mints at random.
    row = conn.execute(
        "SELECT validation_number, validation_system_id FROM validation_pool "
        "WHERE status = 'available' "
        "ORDER BY issue_seq IS NULL, issue_seq, "
        "issued_at IS NULL, issued_at, validation_number LIMIT 1"
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "validation_pool", "PoolExhausted", f"no available validation number for amount_cents={info.amount_cents}",
             current_epoch_id(conn)),
        )
        _safe_commit(conn, now)
        print(f"[{now}] cashout pending (amount_cents={info.amount_cents}) but validation_pool is empty — left unanswered")
        return

    validation_number, validation_system_id = row
    try:
        status = client.send_validation_number(
            validation_system_id=validation_system_id, validation_number=validation_number
        )
    except SASError as e:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "send_validation_number", type(e).__name__, str(e),
             current_epoch_id(conn)),
        )
        _safe_commit(conn, now)
        return

    if status == 0x00:
        conn.execute(
            "UPDATE validation_pool SET status = 'assigned', assigned_at = ?, assigned_amount_cents = ? "
            "WHERE validation_number = ?",
            (now, info.amount_cents, validation_number),
        )
        _safe_commit(conn, now)
        print(f"[{now}] cashout answered: validation_number={validation_number} amount_cents={info.amount_cents}")
    else:
        # 0x80 not in cashout, 0x81 improper validation rejected (Table 15.8b) — the number was never
        # actually consumed, so leave it 'available' for the next attempt rather than burning it.
        print(f"[{now}] validation number rejected by machine (status=0x{status:02X}); left available for reuse")


def check_pool_depth(conn: sqlite3.Connection, now: str, *,
                     min_available: int = DEFAULT_POOL_DEPTH_ALERT,
                     state=None) -> None:
    """Warn while the pool is running out, and say how fast.

    The age alert (D-16) answers "is a top-up reaching this gateway?".
    This answers "will there be a number for the next cashout?", and they
    are not the same question -- see DEFAULT_POOL_DEPTH_ALERT above.

    Reports CONSUMPTION, not just the count, because a depth alone does
    not tell an operator when to top up. Ten numbers left is comfortable
    on a cabinet that dispenses one a day and an emergency on one doing
    six an hour, and assigned_at is already recorded, so the rate is free.

    ``min_available`` is the FLOOR under the threshold, not the threshold:
    the live mark is max(min_available, 20% of the pool size at the last
    fill). 0 disables the check entirely, which is what the tests use.
    """
    if min_available <= 0:
        return
    try:
        available = conn.execute(
            "SELECT COUNT(*) FROM validation_pool WHERE status = 'available'"
        ).fetchone()[0]
    except sqlite3.Error:
        return
    # --pool-depth-alert is the FLOOR, not the threshold. See
    # DEFAULT_POOL_DEPTH_ALERT: the live mark scales with the pool.
    threshold, why = pool_low_water(conn, min_available)
    low = available < threshold

    if not low:
        if state is not None and state.pool_low_since is not None:
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, "validation_pool", "PoolLowCleared",
                 f"low since {state.pool_low_since}; {available} available now",
                 current_epoch_id(conn)))
            _safe_commit(conn, now)
            print(f"[{now}] validation_pool is no longer low ({available} "
                  f"available; was flagged from {state.pool_low_since}).")
            state.pool_low_since = None
        return

    # WHAT COUNTS AS USED (spec change 2026-11-12, open item 2): a number
    # that LEFT THE POOL BY ASSIGNMENT, whatever became of it afterwards.
    #
    # The open item asked whether a number assigned and then voided for a
    # printer jam (VOID_ISSUE_ERROR) counts. It does, and the reason is
    # §11.2: a number is never reused after assignment or void, so the pool
    # has lost it either way. A jam that burns fifty numbers in an hour
    # really does empty the pool in an hour, and the refill really does have
    # to replace fifty. Excluding voids would size the refill from numbers
    # that are not coming back.
    #
    # Revocation is NOT use, and is excluded for free: a revoked row was
    # 'available', so its assigned_at is NULL. That is right -- a revoke
    # comes with a refill, and counting it would spike the rate at exactly
    # the moment the pool is fullest.
    #
    # datetime() ON BOTH SIDES, deliberately. assigned_at is written by
    # datetime.isoformat(), so it carries a 'T' and a '+00:00'; SQLite's
    # datetime() returns ' ' and no offset. Comparing the raw string against
    # datetime(now, '-24 hours') is a LEXICOGRAPHIC comparison in which 'T'
    # (0x54) beats ' ' (0x20), so every row whose calendar date matched the
    # cutoff's counted, whatever its time -- a window that stretched to
    # nearly 48 hours and roughly doubled the rate on the alert that is
    # supposed to say how long is left.
    used = conn.execute(
        "SELECT COUNT(*) FROM validation_pool WHERE assigned_at IS NOT NULL "
        "AND datetime(assigned_at) >= datetime(?, '-24 hours')",
        (now,)).fetchone()[0]
    rate = used / 24.0
    if rate > 0:
        left = f"about {available / rate:.1f}h left at {rate:.1f}/h"
    else:
        left = "nothing dispensed in 24h, so no rate to project from"

    # One row per episode, like the age alert: a condition, not an event.
    if state is None or state.pool_low_since is None:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "validation_pool", "PoolLow",
             f"{available} available, below {threshold} ({why}); "
             f"{used} assigned in 24h",
             current_epoch_id(conn)))
        _safe_commit(conn, now)
        if state is not None:
            state.pool_low_since = now

    print(f"[{now}] ALERT: validation_pool has {available} number(s) "
          f"available, below {threshold} ({why}) -- {left}. "
          f"At zero every cashout becomes a handpay, whatever the printer "
          f"limit says. Top up with examples/pool_replace.py.")


def _pool_age_hours(conn: sqlite3.Connection, now: str) -> float | None:
    """Hours since the oldest still-'available' row entered the pool, or
    None if the pool currently has no available rows at all (that's
    PoolExhausted's condition, a different one — see _handle_cashout_request()).
    A NULL issued_at (a hand-inserted real number with no batch info
    recorded) is treated as unknown age, not zero or infinite — excluded
    from the MIN() rather than guessed at.
    """
    row = conn.execute(
        "SELECT MIN(issued_at) FROM validation_pool WHERE status = 'available' AND issued_at IS NOT NULL"
    ).fetchone()
    oldest = row[0] if row else None
    if oldest is None:
        return None
    return (datetime.datetime.fromisoformat(now) - datetime.datetime.fromisoformat(oldest)).total_seconds() / 3600.0


# A stale pool is a standing condition. Record it when it starts, once an
# hour while it lasts (so it has a duration), and when it clears -- not once
# per cycle, which produced 1302 rows in one hour on the lab database.
POOL_STALE_ROW_INTERVAL_S = 3600.0
POOL_STALE_PRINT_INTERVAL_S = 900.0


# Never more than half the card. Operator, 2026-12-05: *"I don't want to
# use more than %50 of the available capacity of the SD card."*
DB_SHARE_OF_CARD_WARNING = 0.50


def _db_bytes_and_capacity(conn) -> tuple[int | None, int | None]:
    """(bytes the database occupies, bytes the filesystem holds in all).

    The database plus its `-wal` and `-shm`, because those are on the same
    card and a WAL can be large. (None, None) if it cannot be read -- a
    guard that cannot measure says nothing rather than guessing.
    """
    import os
    import shutil
    try:
        row = conn.execute("PRAGMA database_list").fetchall()
        path = next((r[2] for r in row if r[1] == "main" and r[2]), None)
        if not path:
            return None, None
        used = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                used += os.path.getsize(path + suffix)
            except OSError:
                pass
        return used, shutil.disk_usage(os.path.dirname(path) or ".").total
    except Exception:                                           # noqa: BLE001
        return None, None


def _check_pool_age(conn: sqlite3.Connection, now: str, *, max_age_hours: float,
                    state: "PollState | None" = None,
                    monotonic_fn=time.monotonic) -> None:
    """Per the Decisions Annex D-16: a pool older than ~36 hours is
    "genuinely abnormal... either the machine has dispensed nothing in a
    day and a half, or the gateway has been unable to reach the server
    to take a top-up" — raised as an active, repeated alert (the same
    treatment as the existing --db-size-warning-mb check below), never
    used to block dispensing. Age is not an integrity signal (an old
    validation number is exactly as valid as a new one — see D-15/D-16),
    so this is a health signal for a technician, not a validity check;
    nothing here ever refuses or withholds a number on account of age.
    Real order-gap detection (D-16's "sharper signal") needs the actual
    server-issued sequential/batch numbering this reference tool
    deliberately doesn't implement (see the module docstring's note on
    pool_epoch/batch_uuid) — out of scope here for the same reason.
    """
    if max_age_hours <= 0:
        return
    age = _pool_age_hours(conn, now)
    stale = age is not None and age >= max_age_hours

    if not stale:
        # Clearing is worth exactly one row: it is the record that a top-up or
        # a pool replacement actually reached this gateway, which is the thing
        # the alert exists to ask for.
        if state is not None and state.pool_stale_since is not None:
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, "validation_pool", "PoolStaleCleared",
                 f"stale since {state.pool_stale_since}; the oldest available "
                 f"number is now {age if age is None else round(age, 1)}h old",
                 current_epoch_id(conn)),
            )
            _safe_commit(conn, now)
            print(f"[{now}] validation_pool is no longer stale (was flagged "
                  f"from {state.pool_stale_since}).")
            state.pool_stale_since = None
            state.pool_stale_last_row = None
            state.pool_stale_last_print = None
        return

    # ONE CONDITION, NOT ONE ROW PER CYCLE.
    #
    # This used to INSERT a PoolStale row and commit on EVERY cycle the pool
    # was stale. Measured on the lab database: 1302 rows in one hour at the
    # early 2.8s cadence, then ~271/hour for four days -- tens of thousands of
    # rows for a condition that never changed. poll_errors is the table a
    # human reads to find poll FAILURES, and it was swamped: the real signal,
    # ~90 core-meter timeouts an hour, sat underneath a flood of advisory
    # rows that all said the same thing.
    #
    # It was also a write plus a commit every cycle, on a gateway whose whole
    # --mode ring design exists to spare the flash exactly that.
    #
    # So: a row when the condition STARTS, one an hour while it lasts (which
    # is what gives it a duration), and one when it clears. The console line
    # repeats every fifteen minutes rather than every cycle -- often enough
    # that somebody tailing the log cannot miss it, rarely enough that the
    # log stays readable.
    message = f"oldest available number is {age:.1f}h old (>= {max_age_hours}h)"
    if state is None:
        # No state to track an episode with: keep the old behaviour rather
        # than silently dropping the alert.
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "validation_pool", "PoolStale", message,
             current_epoch_id(conn)))
        _safe_commit(conn, now)
        print(f"[{now}] ALERT: validation_pool's oldest available number is "
              f"{age:.1f}h old, at or above --pool-age-alert-hours "
              f"{max_age_hours} — likely no top-up reaching this gateway, or "
              "the machine isn't dispensing. Not a validity problem and not "
              "blocking dispensing (see D-16).")
        return

    mono = monotonic_fn()
    first = state.pool_stale_since is None
    if first:
        state.pool_stale_since = now
    if first or state.pool_stale_last_row is None or (
            mono - state.pool_stale_last_row) >= POOL_STALE_ROW_INTERVAL_S:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "validation_pool", "PoolStale",
             message if first else f"{message}; still stale since {state.pool_stale_since}",
             current_epoch_id(conn)))
        _safe_commit(conn, now)
        state.pool_stale_last_row = mono
    if first or state.pool_stale_last_print is None or (
            mono - state.pool_stale_last_print) >= POOL_STALE_PRINT_INTERVAL_S:
        print(
            f"[{now}] ALERT: validation_pool's oldest available number is {age:.1f}h old, at or above "
            f"--pool-age-alert-hours {max_age_hours} — likely no top-up reaching this gateway, or the "
            "machine isn't dispensing. Not a validity problem and not blocking dispensing (see D-16)."
        )
        state.pool_stale_last_print = mono


# How many times to re-read LP 0x70 after exception 0x67 before concluding
# there is genuinely nothing in escrow. Each read is paced by the transport
# (--min-poll-interval), so 4 spans about a second at the 300ms default --
# nothing against §15.12's thirty-second window, and enough for a validator
# that has raised the exception on insertion but not yet finished moving the
# ticket into the escrow position.
TICKET_ESCROW_READS = 4


def _capture_ticket_in(client, conn: sqlite3.Connection, now: str,
                       state: "PollState | None" = None,
                       escrow_reads: int = TICKET_ESCROW_READS) -> None:
    """Called on exception 0x67: read the ticket's validation data, and ask
    the SERVER what it is worth. Never decide that here.

    Without --server-ticket-authority this is read-only: the ticket is
    recorded and never redeemed, the machine returns it after its own
    thirty-second timeout (§15.12), and nothing on this gateway decides
    what a ticket is worth. With the flag, the question goes to the server
    through validation_queries and the answer comes back the same way; the
    gateway still decides nothing (§9.1).

    THERE IS NO THIRD OPTION, and there used to be. --lab-ticket-authority
    answered from a JSON file of validation numbers on the gateway, bound
    to one cabinet serial. It was removed on 2026-11-15 on the operator's
    instruction — "a server outage must always halt ticket in" — once the
    server round trip was proven on hardware. See
    MIGRATION-SPEC-AMENDMENTS A27 for why the cashdesk makes that stricter
    rather than looser: a ticket issued at the cage is the exact case where
    this process cannot know whether it was already paid.
    """
    # ONE READ USED TO BE ENOUGH, AND IT WAS NOT.
    #
    # This read a single LP 0x70, and if the machine said nothing was in
    # escrow it returned -- no row, no log line, no error. The comment called
    # that "a rare, harmless race". It is neither.
    #
    # The cabinet raises 0x67 when the validator takes the ticket, which is
    # BEFORE the ticket reaches the escrow position. A poller that answers
    # within the same cycle can therefore read 0x70 too early, see no escrow,
    # and silently decline to answer at all -- so the machine waits out
    # §15.12's thirty seconds and hands the ticket back. From the player's
    # side: inserted, rejected, for no visible reason.
    #
    # Observed twice on 2026-11-01 and reproducible: two 0x67 exceptions at
    # 22:06 produced NO ticket_in_events rows at all, and the ticket was only
    # accepted on a third attempt a minute later (id 9, 22:07:30). "Spin
    # once more and it goes in" is this, not the machine being fussy.
    #
    # So: re-read, and when the escrow really is empty, WRITE IT DOWN. A
    # silent return is what made this invisible for weeks -- the one failure
    # that left no trace anywhere, in a table whose whole purpose is that a
    # denied ticket moves no meter and is otherwise unrecoverable.
    ticket = None
    for attempt in range(1, max(1, escrow_reads) + 1):
        try:
            ticket = client.send_ticket_validation_data()
        except SASError as e:
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, "send_ticket_validation_data", type(e).__name__, str(e),
                 current_epoch_id(conn)),
            )
            _safe_commit(conn, now)
            return
        if ticket.ticket_in_escrow:
            if attempt > 1:
                print(f"[{now}] ticket reached escrow on read {attempt}/"
                      f"{escrow_reads} — exception 0x67 fires on insertion, "
                      "before the validator has finished moving it")
            break
    if ticket is None or not ticket.ticket_in_escrow:
        note = (f"NOT ANSWERED: exception 0x67 fired but LP 0x70 reported no "
                f"ticket in escrow across {escrow_reads} read(s). The machine "
                "will hold it for §15.12's thirty seconds and hand it back.")
        conn.execute(
            "INSERT INTO ticket_in_events (captured_at, amount_cents, parsing_code, "
            "validation_data_hex, authority_decision, epoch_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (now, getattr(ticket, "amount_cents", None),
             getattr(ticket, "parsing_code", None),
             ticket.validation_data.hex() if ticket is not None else None, note,
             current_epoch_id(conn)),
        )
        _safe_commit(conn, now)
        print(f"[{now}] {note}")
        return
    # ONE AUTHORITY, AND IT IS NEVER THIS PROCESS (§9.1, operator
    # 2026-11-15: "a server outage must always halt ticket in"). With no
    # server answering, `decision` stays None, the insertion is recorded,
    # and the cabinet hands the ticket back on its own §15.12 timeout.
    decision = None
    if state is not None and state.server_ticket_authority:
        decision = _ask_server_ticket_in(client, conn, ticket, state, now)

    conn.execute(
        "INSERT INTO ticket_in_events (captured_at, amount_cents, parsing_code, "
        "validation_data_hex, authority_decision, epoch_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (now, ticket.amount_cents, ticket.parsing_code,
         ticket.validation_data.hex(), decision, current_epoch_id(conn)),
    )
    _safe_commit(conn, now)
    if decision is None:
        print(f"[{now}] ticket-in captured: amount_cents={ticket.amount_cents} "
              "(not redeemed — see module docstring)")
    else:
        print(f"[{now}] ticket-in captured: amount_cents={ticket.amount_cents} "
              f"-> {decision}")






# Created ONLY when --server-ticket-authority is given. A lab gateway run
# the way it always has been gets no new table and no new statement.
#
# gateway/db.py carries the same DDL for the gateway client, which is a
# separate process and may start first. Two copies, because this module
# must not import the server-link package (tests/test_gateway_frame.py
# asserts that, on the operator's instruction) -- and a test compares the
# two, so they cannot drift.
#
#   pending   LP 0x70 was read; waiting, inside the deadline, for the server
#   answered  the gateway client wrote the server's VALIDATION_RESPONSE
#   acted     LP 0x71 was sent with that answer
#   timeout / backoff / capped / failed
#             refused locally with 0x80; a late answer must NOT be acted
#             on, which is why the client's UPDATE requires state='pending'
VALIDATION_QUERIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS validation_queries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asked_at TEXT NOT NULL,
    validation_number TEXT NOT NULL,
    parsing_code INTEGER,
    reported_amount_cents INTEGER,
    state TEXT NOT NULL DEFAULT 'pending',
    sent_at TEXT,
    answered_at TEXT,
    decision TEXT,
    transfer_code INTEGER,
    amount_cents INTEGER,
    restricted_expiration INTEGER,
    pool_id INTEGER,
    reason TEXT,
    outcome TEXT,
    machine_status INTEGER,
    completion_status INTEGER,
    completed_at TEXT,
    result_sent_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_validation_queries_state
    ON validation_queries (state, id);
"""

# Table 15.12a, HOST -> MACHINE: the codes a host may send to refuse a
# ticket. The server chooses among them (§9.4: "the host chooses the code,
# not the wording"); this range is what the poller will agree to relay.
TICKET_REJECT_CODES = range(0x80, 0x89)
# What the gateway says when it has NO answer -- the server did not reply
# inside the deadline, or the poller is backing off. Table 15.12a: "unable
# to validate (no reason given / other)". Deliberately the neutral one.
TICKET_UNABLE_TO_VALIDATE = 0x80
# How often the waiting poller re-reads its own question. The gateway
# client writes the answer from another process, so this is a read of a
# one-row indexed lookup in a WAL database, not a wire exchange.
TICKET_QUERY_POLL_S = 0.02


def _ask_server_ticket_in(client, conn: sqlite3.Connection, ticket,
                          state: "PollState", now: str, *,
                          clock=time.monotonic, sleep=time.sleep) -> str:
    """§9: ask the SERVER what the escrowed ticket is worth, and tell the
    machine exactly what the server said.

    This is the ONLY path, and the thing that matters about it is that the
    gateway holds no authority. It does not
    look the number up in its own pool, even for a ticket it printed thirty
    seconds ago -- §7.1, "the pool is a routing and issuing mechanism, not a
    validity list" -- because whether that ticket was already paid at the
    cage is something only the server can know. It does not supply the
    amount either: the amount sent in LP 0x71 is the server's ledger figure
    and never the one the ticket reports about itself (§9.1).

    HOW THE QUESTION TRAVELS. The poller owns the serial port and must not
    own a socket (§4.3), so the question is a row in validation_queries.
    The gateway client sends it as VALIDATION_QUERY and writes the
    VALIDATION_RESPONSE back into the same row; this function waits for
    that, bounded by --ticket-query-timeout.

    WHAT THE WAIT COSTS, STATED RATHER THAN HIDDEN. The poll loop is
    single-threaded, so while this waits nothing else is polled. On a
    working link the answer is back in tens of milliseconds. When the
    server is slow the wait runs to the timeout -- two seconds by default,
    against a general-poll ceiling of five -- and then §9.2's backoff stops
    it happening again on the next insertion: for --ticket-query-backoff
    seconds every ticket is refused locally WITHOUT a query, so a
    struggling server is not also made to answer every customer's retry.

    A ticket is always ANSWERED. Silence leaves the machine holding it for
    §15.12's thirty seconds and tells the player nothing.
    """
    if ticket.parsing_code != 0x00 or len(ticket.validation_data) != 9:
        return (f"NOT ANSWERED: parsing code 0x{ticket.parsing_code:02X} with "
                f"{len(ticket.validation_data)} bytes is not Table 15.11b's 00 "
                "with 9 BCD bytes")
    number = decode_bcd(ticket.validation_data)
    digits = f"{number:018d}"

    def _refuse_locally(why: str, state_name: str, query_id=None) -> str:
        note = f"REFUSED LOCALLY 0x{TICKET_UNABLE_TO_VALIDATE:02X} ({why})"
        try:
            result = client.redeem_ticket(
                transfer_code=TICKET_UNABLE_TO_VALIDATE,
                transfer_amount_cents=0, validation_number=number,
                parsing_code=ticket.parsing_code)
            note += (f"; machine status 0x{result.machine_status:02X}")
            status = result.machine_status
        except SASError as e:
            note += f"; LP 0x71 failed: {type(e).__name__}: {e}"
            status = None
        if query_id is None:
            # No query was sent, so there is no row yet. Write one anyway:
            # a ticket refused during a backoff moves no meter and reaches
            # no server, and this row is the only place it ever existed.
            conn.execute(
                "INSERT INTO validation_queries (asked_at, validation_number, "
                "parsing_code, reported_amount_cents, state, outcome, "
                "machine_status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, digits, ticket.parsing_code, ticket.amount_cents,
                 state_name, note, status))
        else:
            # The caller has already taken this row out of 'pending', so
            # the client's conditional write can no longer land on it.
            conn.execute(
                "UPDATE validation_queries SET state = ?, outcome = ?, "
                "machine_status = ? WHERE id = ?",
                (state_name, note, status, query_id))
        _safe_commit(conn, now)
        return note

    # --- §9.2: backoff, then the per-window cap ----------------------------
    at = clock()
    if (state.ticket_query_backoff_until is not None
            and at < state.ticket_query_backoff_until):
        left = state.ticket_query_backoff_until - at
        return _refuse_locally(
            f"query backoff, {left:.0f}s left: the server did not answer an "
            "earlier ticket and is not being asked again yet", "backoff")
    recent = [t for t in (state.ticket_query_times or [])
              if at - t < state.ticket_query_cap_window_s]
    if len(recent) >= state.ticket_query_cap:
        state.ticket_query_times = recent
        return _refuse_locally(
            f"query cap: {len(recent)} queries in the last "
            f"{state.ticket_query_cap_window_s:.0f}s", "capped")
    recent.append(at)
    state.ticket_query_times = recent

    # --- ask ---------------------------------------------------------------
    cursor = conn.execute(
        "INSERT INTO validation_queries (asked_at, validation_number, "
        "parsing_code, reported_amount_cents, state) VALUES (?, ?, ?, ?, 'pending')",
        (now, digits, ticket.parsing_code, ticket.amount_cents))
    query_id = cursor.lastrowid
    if not _safe_commit(conn, now):
        # The question never became durable, so the client cannot see it.
        # Do not wait two seconds for an answer that cannot come.
        return _refuse_locally("the query could not be written", "failed")

    deadline = at + state.ticket_query_timeout_s
    answer = None
    while True:
        row = conn.execute(
            "SELECT state, decision, transfer_code, amount_cents, "
            "restricted_expiration, pool_id, reason FROM validation_queries "
            "WHERE id = ?", (query_id,)).fetchone()
        if row is not None and row[0] == "answered":
            answer = row
            break
        if clock() >= deadline:
            break
        sleep(TICKET_QUERY_POLL_S)

    if answer is None:
        # CLAIM THE ROW FIRST. If the client's answer lands between the
        # last read and here, the UPDATE below matches nothing and the
        # answer stands -- so re-read once rather than refuse a ticket the
        # server allowed a millisecond ago.
        claimed = conn.execute(
            "UPDATE validation_queries SET state = 'timeout' "
            "WHERE id = ? AND state = 'pending'", (query_id,)).rowcount
        _safe_commit(conn, now)
        if claimed:
            state.ticket_query_backoff_until = clock() + state.ticket_query_backoff_s
            print(f"[{now}] ALERT: no VALIDATION_RESPONSE for ...{digits[-6:]} in "
                  f"{state.ticket_query_timeout_s:.1f}s. Refusing tickets "
                  f"locally for {state.ticket_query_backoff_s:.0f}s (§9.2). "
                  "Is the gateway client running and connected?")
            return _refuse_locally(
                f"no answer from the server in "
                f"{state.ticket_query_timeout_s:.1f}s", "timeout", query_id)
        answer = conn.execute(
            "SELECT state, decision, transfer_code, amount_cents, "
            "restricted_expiration, pool_id, reason FROM validation_queries "
            "WHERE id = ?", (query_id,)).fetchone()

    # An answer arrived, so the server is answering: end any backoff.
    state.ticket_query_backoff_until = None
    _, decision, code, amount, expiration, pool_id, reason = answer

    # --- relay it, after checking it is a thing a server may say -----------
    if decision == "allow":
        if code not in TICKET_TRANSFER_CODES.values() or not amount or amount <= 0:
            decision, why = "reject", (
                f"server said ALLOW with transfer code {code!r} and amount "
                f"{amount!r}, which is not a payable ticket")
            code, amount = TICKET_UNABLE_TO_VALIDATE, 0
            reason = f"{why} (server reason: {reason})"
            print(f"[{now}] ALERT: {why}. Refused.")
    elif decision != "reject" or code not in TICKET_REJECT_CODES:
        why = (f"unusable VALIDATION_RESPONSE: decision {decision!r}, "
               f"transfer code {code!r}")
        decision, code, amount = "reject", TICKET_UNABLE_TO_VALIDATE, 0
        reason = f"{why} (server reason: {reason})"
        print(f"[{now}] ALERT: {why}. Refused.")
    if decision == "reject":
        amount = 0

    restricted = decision == "allow" and code == TICKET_TRANSFER_CODES["restricted"]
    if decision == "allow":
        note = f"SERVER ALLOW: {amount} cents, transfer code 0x{code:02X}"
        if ticket.amount_cents and ticket.amount_cents != amount:
            note += f" (machine reported {ticket.amount_cents})"
    else:
        note = f"SERVER REJECT 0x{code:02X} ({reason})"
    status = None
    try:
        result = client.redeem_ticket(
            transfer_code=code, transfer_amount_cents=amount,
            validation_number=number,
            restricted_expiration=(expiration or 0) if restricted else 0,
            pool_id=(pool_id or 0) if restricted else 0,
            parsing_code=ticket.parsing_code)
        status = result.machine_status
        note += (f"; machine status 0x{status:02X} "
                 f"{describe_redemption_status(status)}")
    except SASError as e:
        # Indistinguishable from here: the machine may have acted. The
        # server's lease is what resolves it (§9.3) -- with no completion
        # status it expires into UNKNOWN_REDEMPTION, never back to Open.
        note += f"; LP 0x71 failed: {type(e).__name__}: {e}"
    conn.execute(
        "UPDATE validation_queries SET state = 'acted', outcome = ?, "
        "machine_status = ? WHERE id = ?", (note, status, query_id))
    _safe_commit(conn, now)
    return note


def _acknowledge_aft_transfer(client, conn: sqlite3.Connection, now: str,
                              state=None) -> None:
    """Called on exception 0x69: read the completion status and ACKNOWLEDGE it.

    THE ACKNOWLEDGEMENT IS NOT OPTIONAL. §8.8: a transfer answered with
    pending status 0x40 completes with exception 0x69, and "if the host does
    not respond with a proper interrogation poll, the gaming machine must
    reissue exception 69 every 15 seconds until the host polls for and
    acknowledges the completion status". Measured on an EGT Premier: 15.2
    seconds, indefinitely.

    0x69 is a PRIORITY exception, so it bypasses §2.2.1's queue and arrives
    ahead of everything waiting. An unacknowledged transfer therefore does not
    merely leave a loose end -- it installs a permanent 15-second beat at the
    FRONT of the exception stream and pushes real events behind it.

    Until 2026-11-03 this poller did not handle 0x69 at all.
    `grep 0x69 examples/sql_poll_logger.py` returned nothing, while
    aft_push_credits.py had done it correctly all along. That mattered because
    the poller is the process that will perform transfers once the bill-
    validator bridge exists (docs/project/AFT-BRIDGE-DESIGN.md, in the
    private repository).

    transfer code FF is the acknowledging form; FE reads the same status
    WITHOUT acknowledging and does not stop the reissue, so it is not what
    this wants.
    """
    try:
        result = client.aft_interrogate_transfer(0x00, acknowledge=True)
    except SASError as e:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "aft_interrogate_transfer", type(e).__name__, str(e),
             current_epoch_id(conn)))
        _safe_commit(conn, now)
        print(f"[{now}] exception 0x69 (AFT transfer complete) could NOT be "
              f"acknowledged: {type(e).__name__}: {e}. §8.8 means the machine "
              "will reissue it every 15 seconds, as a priority exception, "
              "until it is.")
        return

    note = (f"transfer status 0x{int(result.transfer_status):02X}, "
            f"receipt status 0x{int(result.receipt_status):02X}")
    conn.execute(
        "INSERT INTO aft_transfer_completions (captured_at, buffer_position, "
        "transfer_status, receipt_status, transfer_type, cashable_amount, "
        "restricted_amount, nonrestricted_amount, transaction_id, "
        "transaction_date, transaction_time, asset_number, note, epoch_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (now, result.transaction_buffer_position, result.transfer_status,
         result.receipt_status, result.transfer_type, result.cashable_amount,
         result.restricted_amount, result.nonrestricted_amount,
         result.transaction_id, result.transaction_date,
         result.transaction_time, result.asset_number, note,
         current_epoch_id(conn)))
    # THE MONEY LEDGER. Only a SUCCESSFUL completion is money -- an AFT
    # requested is not, and a failed transfer moved nothing. Direction
    # comes from the spec's own bit: §8.3's transfer types with 0x80 set
    # are "from gaming machine to host", everything else is to the
    # machine.
    #
    # TO-TICKET TRANSFERS (0x20, 0x60) ARE DELIBERATELY NOT LEDGERED
    # HERE. They produce a ticket, and that ticket is ledgered by
    # ticket_out_history on its own path -- booking both would count one
    # movement twice and invent a second segment boundary for it.
    _ledger_aft_completion(conn, result, now)
    _safe_commit(conn, now)
    # WHATEVER THE TRANSFER WAS, it is no longer in progress -- so a §8.7
    # decline may be sent again. Cleared unconditionally rather than only
    # for transactions whose id starts DECLINE: a credit push completing
    # also ends the transfer that would have made the next decline answer
    # 0xC0, and the cabinet has only one transfer in progress at a time.
    if state is not None:
        state.aft_decline_pending_since = None
    print(f"[{now}] AFT transfer complete (0x69) acknowledged: {note}; "
          f"cashable={result.cashable_amount} restricted={result.restricted_amount} "
          f"nonrestricted={result.nonrestricted_amount} "
          f"id={result.transaction_id!r}")


def _capture_ticket_in_completion(client, conn: sqlite3.Connection, now: str,
                                  *, stamp_query: bool = False) -> None:
    """Called on exception 0x68: the machine's redemption cycle finished
    — stacked or rejected, not which one (Appendix A of the project's own
    Technical v3: "Announces that the cycle finished, not that it
    succeeded"). Reads the outcome via redeem_ticket_status() — the safe,
    read-only LP 71/FF status query (transfer code FF, §15.12b), never
    redeem_ticket() itself, so this stays inside the same read-only
    boundary as _capture_ticket_in(): this tool observes what happened to
    a ticket, it never decides what should happen to one.

    machine_status 0xFF means no completed cycle since the machine was
    last polled — the exception fired, but the race is already over by
    the time this read landed. Logged as-is rather than filtered out:
    that itself is informative (a fast, easily-missed cycle), not an
    error.
    """
    try:
        result = client.redeem_ticket_status()
    except SASError as e:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "redeem_ticket_status", type(e).__name__, str(e),
             current_epoch_id(conn)),
        )
        _safe_commit(conn, now)
        return
    conn.execute(
        "INSERT INTO ticket_in_completions (captured_at, machine_status, "
        "amount_cents, parsing_code, validation_data_hex, epoch_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (now, result.machine_status, result.amount_cents, result.parsing_code,
         result.validation_data.hex(), current_epoch_id(conn)),
    )
    # THE MONEY LEDGER. Here rather than at the 0x67 that announced the
    # ticket, because a ticket INSERTED is not money and a ticket
    # REDEEMED is -- Fable's suggestion 2. A refused ticket reaches this
    # function too, so the status decides: only a redemption that
    # actually credited the machine is a movement, or a rejected ticket
    # would open a segment.
    #
    # The ticket's own validation data is the reference, so a re-read of
    # the same redemption cannot double it.
    if _ticket_in_was_redeemed(result):
        import play_sessions
        play_sessions.record_movement(
            conn, movement="ticket_in",
            amount_cents=result.amount_cents, occurred_at=now,
            reference=f"vd:{result.validation_data.hex()}",
            origin="ticket_in_completions")
    # §9.1 step 6: the completion status belongs to the question that
    # preceded it, so the gateway client can send REDEMPTION_RESULT for THAT
    # query. One cabinet holds one ticket in escrow at a time, so the most
    # recent answered-or-refused query with no completion is the one. A
    # status in the "not finished" categories (waiting 0x20, pending 0x40)
    # or 0xFF (no cycle) is not a completion and is not stamped.
    #
    # Only with --server-ticket-authority: without it there is no such
    # table and this function is exactly what it was.
    category = result.machine_status >> 5
    if (stamp_query and result.machine_status != 0xFF
            and category not in (0b001, 0b010)):
        conn.execute(
            "UPDATE validation_queries SET completion_status = ?, "
            "completed_at = ? WHERE id = (SELECT id FROM validation_queries "
            "WHERE completion_status IS NULL AND state <> 'pending' "
            "ORDER BY id DESC LIMIT 1)",
            (result.machine_status, now))
    _safe_commit(conn, now)
    print(f"[{now}] ticket-in completion captured: machine_status=0x{result.machine_status:02X} amount_cents={result.amount_cents}")


BILL_ACCEPTED_EXCEPTION = 0x4F


def _ledger_bill_in(conn: sqlite3.Connection, code: int,
                    fields: dict | None, now: str) -> None:
    """One ledger row for a bill the EGM's own validator accepted.

    **THE AMOUNT IS NULL FOR NOW, AND THAT IS A GAP RATHER THAN A
    DESIGN.** An earlier version of this docstring argued the amount was
    unknowable because "the same code is different money in different
    currencies". The operator corrected it, 2026-12-02, and he is right:

      * the DENOMINATION CODE is distinct per face value, so the value
        IS knowable -- 1, 2, 5, 10, 20, 50, 100 are proven on his
        cabinets and higher ones exist;
      * C-7 carries a per-denomination counter for each of them (0x40
        upward, 24 of them, all present in this poller's meter set), so
        the machine itself reports the breakdown;
      * **a machine has ONE accounting currency and it cannot change
        without a RAM clear**, so the currency is a per-machine constant
        the server attaches. It was never a per-bill unknown.

    What is genuinely missing is the mapping from §12.5.1's code to a
    face value, which this repository has never established on hardware.
    It is not guessed here, because a wrong amount in a money ledger is
    worse than a NULL beside the exact codes that produced it -- but it
    is a measurement waiting to be taken, not a property of the problem.

    **AND IT CAN BE DERIVED WITH NO TABLE AT ALL, which is the proposal
    for the lab run:** this event carries `bills_of_this_type`, the
    machine's own cumulative count for that denomination. Insert one bill
    and the C-7 per-denomination counter that moves to match identifies
    the face value empirically, on that cabinet, in its own currency.
    The operator has asked for a live experiment to settle the
    accounting-denomination / credits / amount relationships, and this is
    one of them.

    Meanwhile the per-sweep reconciliation supplies a cents figure from
    the aggregate bills-accepted meter, so the money is not lost.

    THIS IS THE EGM-VALIDATOR PATH ONLY. Where the validator is on the
    GATEWAY instead, no 0x4F ever fires, the EGM's bill meters stay zero
    and AFT-in carries the value -- a different source writing the same
    row shape, which is what `origin` is for. Both paths are live at
    once, in different properties.
    """
    if code != BILL_ACCEPTED_EXCEPTION or not isinstance(fields, dict):
        return
    try:
        country = fields.get("country_code")
        denom = fields.get("denomination_code")
        count = fields.get("bills_of_this_type")
        # The reference is the machine's own cumulative count of bills of
        # this denomination, so the same acceptance cannot be ledgered
        # twice if the exception is reissued.
        reference = (f"bill:{country}:{denom}:{count}"
                     if None not in (country, denom, count) else None)
        import play_sessions
        play_sessions.record_movement(
            conn, movement="bill_in", amount_cents=None, occurred_at=now,
            reference=reference, origin="exception_0x4F")
    except Exception:                                           # noqa: BLE001
        return


def _ledger_handpay(conn: sqlite3.Connection, info, now: str, *,
                    row_id) -> None:
    """One ledger row for a handpay lockup. `level` decides TWO things.

    FABLE'S SUGGESTION 6 asked which field separates a cancelled-credit
    handpay from a jackpot. It is `level`, and the evidence is in our own
    model rather than in a guess -- saspy/models.py's
    HandpayInformation docstring, from the spec's note on the Amount
    field:

        "amount_cents is in cents if any portion is from a progressive
        win, otherwise in SAS accounting denom units -- the machine does
        not say which, so the caller has to know from context"

    So `level` is also the UNIT selector, and getting it wrong is a
    hundred-fold money error rather than a mislabelling:

        level > 0   a progressive win -> movement 'jackpot', and the
                    amount is already CENTS
        level == 0  no progressive part -> movement 'handpay', and the
                    amount is in ACCOUNTING DENOM UNITS, so it needs the
                    accounting denomination from LP 0x1F to become money

    **WHICH IS WHY LP 0x1F HAD TO BE READ FIRST.** Before 2026-12-02 the
    accounting denomination existed nowhere, so a level-0 handpay could
    not be converted at all. With it still unknown the amount is left
    NULL rather than guessed -- a handpay booked in the wrong unit is the
    worst row in this table.

    A level-0 lockup is a cancelled-credit handpay OR a non-progressive
    paytable win too large to pay from the hopper; the queue cannot
    separate those two, and they feed different meters. The per-sweep
    meter reconciliation is what distinguishes them, which is the second
    reason not to guess here.
    """
    try:
        level = int(getattr(info, "level", 0) or 0)
        amount = int(getattr(info, "amount", 0) or 0)
        if level > 0:
            movement, amount_cents = "jackpot", amount
        else:
            movement = "handpay"
            row = conn.execute(
                "SELECT accounting_denomination FROM interrogations "
                "WHERE accounting_denomination IS NOT NULL "
                "ORDER BY id DESC LIMIT 1").fetchone()
            denom = None if row is None or row[0] is None else int(row[0])
            # NULL rather than a guess: see the docstring.
            amount_cents = amount * denom if denom else None
        import play_sessions
        play_sessions.record_movement(
            conn, movement=movement, amount_cents=amount_cents,
            occurred_at=now, reference=f"hp:{row_id}",
            origin="handpay_queue")
    except Exception:                                           # noqa: BLE001
        return


AFT_TO_HOST_BIT = 0x80
# §8.3 defines transfer types whose funds go to a printed ticket. THE
# OPERATOR SAYS THESE DO NOT OCCUR on his floors (2026-12-02): *"AFT-to-
# ticket transfers don't exist. Aft is transferred in or out."* The case
# that looks like one is an AFT in followed by a cashout with no game
# played, and that is two real movements rather than one.
#
# So they are NOT skipped -- an earlier version dropped them silently to
# avoid double-counting a ticket, which would mean a money movement
# vanishing without trace if one ever did arrive. They are ledgered by
# direction like everything else AND warned about loudly, because the
# right response to "this cannot happen" appearing in a money path is to
# find out, not to discard it.
AFT_TO_TICKET_TYPES = (0x20, 0x60)


def _ledger_aft_completion(conn: sqlite3.Connection, result,
                           now: str) -> None:
    """One ledger row for a successful AFT completion, or none."""
    try:
        if int(result.transfer_status) != 0x00:
            return                      # not a successful transfer
        kind = int(result.transfer_type)
        if kind in AFT_TO_TICKET_TYPES:
            print(f"[{now}] *** AFT TO TICKET (transfer type 0x{kind:02X}) "
                  f"and the operator's position is that these do not occur. "
                  f"It is being ledgered by direction like any other "
                  f"transfer, and its funds may ALSO appear as a "
                  f"ticket_out -- check for a double count before trusting "
                  f"either. Transaction {result.transaction_id!r}.",
                  file=sys.stderr)
        total = (int(result.cashable_amount or 0)
                 + int(result.restricted_amount or 0)
                 + int(result.nonrestricted_amount or 0))
        reference = str(result.transaction_id or "").strip()
        import play_sessions
        play_sessions.record_movement(
            conn,
            movement="aft_out" if kind & AFT_TO_HOST_BIT else "aft_in",
            amount_cents=total, occurred_at=now,
            reference=f"aft:{reference}" if reference else None,
            origin="aft_transfer_completions")
    except Exception:                                           # noqa: BLE001
        # A money path. A ledger fault costs a ledger row and nothing
        # more; the completion row above is already written.
        return


def _ticket_in_was_redeemed(result) -> bool:
    """Did this completion actually credit the machine?

    §15.12's machine status is a 3-bit category in the top bits, and
    category 0 is 'redeemed' -- the same split the validation_queries
    view uses. Everything else is waiting, pending, rejected,
    incompatible or no-information, and 0xFF means no cycle at all.

    It matters because a REFUSED ticket reaches the same completion
    handler as a redeemed one. Ledgering on arrival rather than on
    outcome would book money that never moved and open a segment on a
    ticket the machine handed straight back.
    """
    status = int(getattr(result, "machine_status", 0xFF))
    return status != 0xFF and (status >> 5) == 0


def _capture_handpay(client, conn: sqlite3.Connection, now: str,
                     state: "PollState | None" = None,
                     monotonic_fn=time.monotonic) -> None:
    """Called on exception 0x51. Issues the long poll 0x1B that §7.8.1
    REQUIRES, and without which the machine never stops shouting.

    Section 7.8.1 is explicit, and it is about a queue rather than a lock:
    "When a handpay occurs, the gaming machine stores all pertinent data
    required for the 1B long poll in the handpay queue and sends exception
    51 ... When long poll 1B is received, the oldest unreported entry in the
    queue is sent to the host. When the gaming machine's response is
    acknowledged, this entry is marked as reported or removed from the
    queue."

    And the consequence of not reading it: "If the 1B long poll is not
    received from the host within fifteen seconds after exception 51 has
    been sent and acknowledged, the gaming machine will re-issue exception
    51 every fifteen seconds as long as the entry is in the queue."

    This poller used to log 0x51 and read nothing, which produced exactly
    that on an EGT Premier: 0x51 every fifteen seconds for minutes on end,
    on a machine that was NOT locked and was being played normally
    throughout. The exception was reporting an unreported QUEUE ENTRY, not a
    live handpay condition -- a distinction the exception's own text
    ("handpay is pending") actively hides.

    The stakes are higher than noise. The queue holds a minimum of five
    entries and §7.8.1 says "if the handpay queue is already full, the
    oldest handpay record will be lost". A host that never reads 1B
    therefore loses handpay records -- money events -- once the sixth one
    arrives. Reading is not optional politeness; it is how the queue drains.

    All zeros is a normal answer, not a failure: §7.8.1 says "long poll 1B
    returns all zeros if a handpay record has been reported and
    acknowledged, and a subsequent exception 51 has not been issued and
    acknowledged". So a second read of the same entry reads zero, and that
    is recorded as such rather than as a handpay of 0.00.

    This reads and records. It does NOT reset the handpay -- that is long
    poll 0x94, it moves money, and it belongs to a human running
    examples/handpay_clear.py, not to a logger.

    Nothing in this file acts on that clock. --lab-auto-handpay-reset,
    which once sent LP 0x94 when it ran long, was removed on 2026-11-15
    with the lab ticket authority (MIGRATION-SPEC-AMENDMENTS A27). The
    clock is kept because the AGE of an unattended lockup is worth
    reporting even when nothing is allowed to clear it.
    """
    try:
        info = client.send_handpay_information()
    except SASError as e:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "send_handpay_information", type(e).__name__, str(e),
             current_epoch_id(conn)),
        )
        _safe_commit(conn, now)
        return
    all_zeros = not (info.amount or info.partial_pay or info.level
                     or info.progressive_group)
    cur = conn.execute(
        "INSERT INTO handpay_queue (captured_at, progressive_group, level, amount, "
        "partial_pay, reset_id, all_zeros, epoch_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (now, info.progressive_group, info.level, info.amount, info.partial_pay,
         info.reset_id, int(all_zeros), current_epoch_id(conn)),
    )
    # THE MONEY LEDGER. Never for an all-zeros read: §7.8.1 reissues 0x51
    # every fifteen seconds until acknowledged, so the same lockup is
    # read repeatedly, and the code above already knows such a read is a
    # re-read rather than a new lockup. Ledgering it would double the
    # money and advance the segment for a handpay that happened once.
    if not all_zeros:
        _ledger_handpay(conn, info, now, row_id=cur.lastrowid)
    _safe_commit(conn, now)
    if state is not None and not all_zeros:
        # An all-zeros read is a re-read of an already-reported entry, not a
        # new lockup, so it must not restart the clock -- otherwise a 0x51
        # reissue would keep pushing the deadline out forever and the
        # auto-reset would never fire.
        if state.handpay_pending_since is None:
            state.handpay_pending_since = monotonic_fn()
    if all_zeros:
        print(f"[{now}] handpay queue read (0x1B): all zeros -- the entry was "
              f"already reported and acknowledged (§7.8.1)")
    else:
        print(f"[{now}] handpay queue entry read (0x1B): level=0x{info.level:02X} "
              f"amount={info.amount} partial_pay={info.partial_pay} "
              f"reset_id=0x{info.reset_id:02X}; the queue entry is now reported, "
              f"so the 15-second 0x51 reissue should stop")
        # Only for CANCELLED CREDITS (0x80). A jackpot is the cabinet paying
        # a win and its composition is not in question; a cashout that fell
        # back is the player's own balance leaving as cash, and that is the
        # one an attendant has to judge with nothing to judge it on.
        if info.level == HANDPAY_LEVEL_CANCELLED_CREDITS:
            for line in handpay_composition(conn):
                print(line)


# A24: WHAT A HANDPAY IS MADE OF, AND WHAT CANNOT BE KNOWN
#
# Measured 2026-11-11. Two cashouts on the lab cabinet, 31 seconds apart:
# 7,167.17 cashable printed a Cashable Voucher, and 2,761.41 derived from a
# Promotional Voucher became a handpay -- 2.6x SMALLER, under the same
# 20,000 printer limit. Credit type, not amount.
#
# The operator's objection, which is the reason this function exists:
#
#   "when it locks up for handpay, attendant has no way to know if it's a
#    promo credit or cash credit. And handpays are paid in cash, so
#    indirectly we're letting the customer turn a promo ticket into cash
#    even without visiting cashdesk and without anyone's consent."
#
# He is right, and SAS cannot fix it. The cabinet keeps exactly two balance
# meters -- c7_current_credits and c7_current_restricted_credits -- so
# RESTRICTED is separable and NONRESTRICTED PROMOTIONAL is not. The machine
# is not withholding it; it stopped distinguishing the moment the credits
# landed, because by its own rules nonrestricted promotional IS cash.
#
# So this reports three things and is careful about which is which: the
# restricted portion, which is READ; the most recent promotional money seen
# arriving, which is a POINTER and an upper bound, not a measurement; and
# the limitation itself, because an attendant told "no promo detected" would
# be worse off than one told nothing.
#
# The real control is upstream and is recorded in A24: promotions issued as
# RESTRICTED print "Playable Only" and never reach this path at all.
def handpay_composition(conn: sqlite3.Connection) -> list[str]:
    """What the host can say about the money in a cancelled-credits handpay.

    Best effort from meters already stored. Returns display lines, empty if
    nothing is known -- silence is correct when there is nothing to add.
    """
    out: list[str] = []
    try:
        row = conn.execute(
            "SELECT c7_current_credits, c7_current_restricted_credits "
            "FROM meters_history "
            "WHERE c7_current_restricted_credits IS NOT NULL "
            "ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return out
    if row and row[1] is not None:
        total, restricted = row[0], row[1]
        if restricted:
            out.append(f"    RESTRICTED portion of the balance: {restricted} "
                       f"(read from c7_current_restricted_credits)")
        else:
            out.append("    restricted portion: 0 -- so none of this is "
                       "'Playable Only' money")
        if total is not None:
            out.append(f"    balance at that reading: {total}")
    try:
        promo = conn.execute(
            "SELECT polled_at, c7_nonrestricted_ticket_in_cents FROM meters_history "
            "WHERE c7_nonrestricted_ticket_in_cents IS NOT NULL "
            "ORDER BY id DESC LIMIT 2").fetchall()
    except sqlite3.Error:
        promo = []
    if len(promo) == 2 and None not in (promo[0][1], promo[1][1]):
        moved = promo[0][1] - promo[1][1]
        if moved > 0:
            out.append(f"    ** NONRESTRICTED PROMOTIONAL money arrived "
                       f"recently: {moved} cents, by {promo[0][0]}. It is "
                       f"indistinguishable from cash in the balance, so it "
                       f"MAY be part of this handpay. An upper bound, not a "
                       f"measurement.")
    if out:
        out.append("    Nonrestricted promotional credits cannot be separated "
                   "from cashable in any SAS balance meter (A24). Absence of "
                   "the line above is not evidence that none is present.")
    return out


# ---------------------------------------------------------------------------
# LAB ONLY: the poller acting on money by itself
# ---------------------------------------------------------------------------
#
# READ THIS BEFORE ENABLING EITHER OF THE TWO FLAGS BELOW.
#
# Everything else in this file is a gateway: it observes, records and
# reconciles, and the one thing it refuses to do is decide what money is
# worth. Two features break that deliberately, for one reason -- an
# unattended overnight soak on a lab cabinet stops dead the first time a
# jackpot locks it up or the credits run out, and a soak that stops at 1am
# measures nothing after 1am.
#
# They must never run on a floor. A poller that clears handpays by itself
# records a jackpot as paid when nobody paid it; a poller that pushes credits
# by itself is a money printer with a cron job. Neither failure is subtle and
# neither is recoverable from the meters, because the meters will agree with
# the gateway -- they will both be wrong in the same direction.
#
# THE GATE. Both require --lab-ticket-authority to be in effect, and that is
# not decoration. The lab ticket file is the project's existing statement of
# "this is the lab cabinet": it binds to one machine by serial (falling back
# to asset number, §4.4), it carries a hard 2026-11-30 expiry, and the run
# exits rather than act against any other cabinet. Reusing it means these two
# features inherit that binding and that expiry for free and cannot be
# switched on against a floor machine by a stray flag in a unit file.
# deploy/nimasas-poller.service carries none of the three.

# LP 0x1B (§7.8, Table 7.8) Level. MANUAL.md §7.4 and amendment A18:
# 0x80 is cancelled credits -- a cashout that fell back to a handpay --
# and 0x00 is a win the cabinet wants an attendant to pay. The two need
# different handling, because only the first has a composition anyone can
# argue about (A24).
HANDPAY_LEVEL_JACKPOT = 0x00
HANDPAY_LEVEL_CANCELLED_CREDITS = 0x80

# Below a minute you are not clearing an unattended lockup, you are racing the
# attendant walking towards the machine.

# Table 8.3e. Named because the message it produces has to name the pool,
# and a bare 0x8F in a condition is the kind of literal nobody recognises.
AFT_STATUS_RESTRICTED_POOL_MISMATCH = 0x8F
# Table 8.3e's "gaming machine unable to perform transfers at this time".
# MEASURED on this cabinet across three cells, 2026-11-26/27 (burst arms
# D3/D4/D5): it is returned for a restricted transfer that would commit a
# NEW pool while a game is in progress. The same transfer succeeds on an
# idle machine, and a transfer onto the pool the machine already holds
# succeeds under full load. Neither load nor restricted alone provokes it.
AFT_STATUS_UNABLE_AT_THIS_TIME = 0x87
# Table 8.3e's category for a transfer that fully succeeded, taken from
# the decoder itself so the two can never drift.
AFT_CATEGORY_SUCCESSFUL = describe_aft_transfer_status(0x00)[0]

AFT_PUSH_MAX_PER_RUN = 40
AFT_PUSH_MAX_TOTAL_CENTS = 200_000
AFT_PUSH_MIN_INTERVAL_S = 120.0
# Three independent ceilings, because the failure mode that matters is a loop:
# a credit read that always comes back zero (a machine that stops answering LP
# 0x74 reads as broke, not as silent) would otherwise push every cycle until
# morning. Whichever ceiling is hit first stops the feature for the rest of
# the run -- it does not pause and retry, because a run that has pushed forty
# times has something wrong with it that another push will not fix.


def _record_lab_action(conn: sqlite3.Connection, now: str, action: str,
                       detail: str, outcome: str) -> None:
    conn.execute(
        "INSERT INTO lab_auto_actions (occurred_at, action, detail, outcome, "
        "epoch_id) VALUES (?, ?, ?, ?, "
        "(SELECT id FROM machine_epochs WHERE ended_at IS NULL "
        "ORDER BY id DESC LIMIT 1))", (now, action, detail, outcome))
    _safe_commit(conn, now)
    print(f"[{now}] LAB AUTO {action}: {detail} -> {outcome}")






class _MeterSupport:
    """Which optional meter polls this machine has ever answered.

    Section 4.4 requires a machine that does not support a long poll to
    ignore it silently, so for a single-meter poll there is no way to tell
    "unsupported" from "no answer" in one exchange: both are a timeout.
    Treating either as a cycle-aborting failure means a machine missing any
    one optional meter can never write a meter row at all -- and that is not
    hypothetical. A cashless machine has no hopper, so LP 0x2C
    (SEND_CURRENT_HOPPER_LEVEL) never answers, and on the first EGT Premier
    tested it aborted every cycle before a single row was written.

    The distinction is therefore made over time rather than per exchange: a
    poll that has NEVER answered is taken as unsupported and its column left
    NULL, while a poll that HAS answered before and now times out is a real
    failure and still aborts the cycle. A column that is permanently NULL
    does not misrepresent "as of polled_at" -- the machine has no such meter.
    One that was populated yesterday and is missing today does, which is why
    the two are not treated alike.
    """

    def __init__(self):
        self.answered: set[str] = set()
        self.unsupported: set[str] = set()

    def record_success(self, name: str) -> None:
        self.answered.add(name)
        self.unsupported.discard(name)

    def is_known_good(self, name: str) -> bool:
        return name in self.answered

    def record_unsupported(self, name: str) -> None:
        self.unsupported.add(name)


METER_SUPPORT = _MeterSupport()


def _poll_optional(support: _MeterSupport, name: str, fn, *args):
    """A meter poll whose absence is a per-column NULL rather than a fault.

    Only a timeout is taken as "unsupported", because silence is the one
    thing section 4.4 specifies for an unsupported long poll. A checksum or
    address error is a real fault whatever the machine supports, and still
    aborts the cycle. And a timeout from a poll that has answered before is
    a real failure too -- that is the whole point of keeping the ledger.
    """
    try:
        result = fn(*args)
    except SASTimeoutError as e:
        if support.is_known_good(name):
            raise _MeterPollFailure(name, e) from e
        support.record_unsupported(name)
        return None
    except SASError as e:
        raise _MeterPollFailure(name, e) from e
    support.record_success(name)
    return result


class _MeterSweepAbandoned(Exception):
    """Internal signal: a sweep is abandoned mid-flight, grouped money
    meters included, SO THAT THE DRAIN FAST POLL CAN ENGAGE.

    THE OPERATOR'S RULE, 2026-12-05, after correcting a wider reading of
    it that this side had built:

        "Abandon mid sweep grouped money meters to let drain-fast-poll
         engage; after it is engaged, don't defer grouped money meters
         again"

    SO THE ABANDONMENT IS INSTRUMENTAL AND IT HAPPENS ONCE. The thing it
    buys is engagement, not quiet. A grouped poll being pre-empted 24
    times holds the wire for seconds -- a sweep reached 9.6s on
    2026-11-13 that way, while a cashout went to handpay -- and until
    that sweep ends the fast poll rate cannot be applied. Dropping out of
    it mid-group applies the rate NOW. From the next cycle the grouped
    money meters are read again, every cycle, as they always were.

    WHAT THIS IS NOT. It is not a statement that meters rank below
    events: his ladder puts the ticket validation pool first and the C-7
    table sweep last, and the grouped money meters sit above the optional
    sweeps, not with them. The first version of this class said otherwise
    -- that every meter poll stayed abandoned for the whole drain episode
    -- which came from reading "including but not limited with ... 8
    grouped meters" without its purpose clause. He corrected it: *"That's
    my mistake; I should have been clearer."* It was a misreading on this
    side either way, because the sentence that followed named the purpose.

    SO THE GUARD IS ARMED ONLY WHILE THE FAST POLL IS NOT YET ENGAGED,
    and only when there is a fast poll to engage at all. With
    --drain-fast-poll off there is nothing to break out FOR, so the
    grouped polls are never abandoned.

    AND WHAT DID NOT CHANGE, on his word -- "I'm not trying to change
    current drain priority service, it was successfully accepting Aft in,
    ticket in and ticket out during our tests." Nothing here touches when
    drain priority engages, the fast poll rate, the enter and leave
    fractions, the probe's `min_seconds`, or the AFT and ticket paths.

    Distinct from _MeterPollFailure on purpose: that one means the LINK
    may be dead and starts the comms-gap clock. This one means the link is
    fine and busy, so starting that clock would manufacture an outage out
    of a working cabinet under load.
    """

    def __init__(self, after: str, exchanges: int):
        super().__init__(f"meter sweep abandoned mid-group so the drain "
                         f"fast poll can engage now (after {exchanges} "
                         f"exchange(s), at {after})")
        self.after = after
        self.exchanges = exchanges


class _MeterPollFailure(Exception):
    """Internal signal: one meter poll failed. Carries which poll and the
    original SASError so the caller can log a precise poll_errors row.
    Any failure anywhere in _poll_all_meters() aborts the whole cycle's
    meter write — see poll_and_log() and the module docstring for why:
    a row that's fresh in some meter columns and stale or missing in
    others would misrepresent what "as of polled_at" means.
    """

    def __init__(self, poll_name: str, original: SASError):
        super().__init__(f"{poll_name}: {original}")
        self.poll_name = poll_name
        self.original = original


def _poll_all_meters(
    client,
    *,
    now: str = "",
    full_sweep: bool = True,
    table_c7_sweep: bool = True,
    c7_money_fallback: bool = False,
    c7_said: dict | None = None,
    c7_from_fallback: set | None = None,
    # FILLED, NOT READ: meter code -> the BCD byte count the MACHINE
    # declared for it (§7.21b's size byte). Same out-parameter shape as
    # c7_said, because this function takes no database and must not start
    # to -- the caller persists it.
    c7_sizes: dict | None = None,
    validation_meters_sweep: bool = True,
    last_accepted_bill_poll: bool = True,
    heartbeat=None,
    heartbeat_every: int = 8,
    give_up_optional=None,
    on_preempted=None,
    burst_preemptions: int = DRAIN_BURST_PREEMPTIONS,
    polls_made: list | None = None,
    # ABANDON THE GROUPED MONEY METERS TOO, but only while the drain fast
    # poll has not yet engaged -- his rule, 2026-12-05: "Abandon mid sweep
    # grouped money meters to let drain-fast-poll engage; after it is
    # engaged, don't defer grouped money meters again". Separate from
    # give_up_optional because it is armed and disarmed on a different
    # condition. See _MeterSweepAbandoned.
    give_up_core=None,
) -> dict:
    """Poll every meter this tool knows how to read, in one pass, and
    return {column: value} covering every name in ALL_METER_FIELDS.
    Raises _MeterPollFailure on the first failure, naming exactly which
    poll failed. When ``full_sweep`` is False, the ~39 SINGLE_METER_COLUMNS
    are skipped and left as None (NULL) in the returned row rather than
    polled — a lighter-weight cycle for hardware where that much extra
    wire traffic per cycle isn't affordable; see --skip-full-meter-sweep.
    When ``table_c7_sweep`` is False, the ~154 TABLE_C7_EXTENDED_COLUMNS
    are likewise skipped and left None; see --skip-table-c7-sweep. The
    two sweeps are independent: LP 0x6F (this one) is far more
    wire-efficient per meter than the single-meter LP sweep (12 meters
    per exchange instead of 1), so it's worth keeping on even where the
    single-meter sweep isn't. When ``validation_meters_sweep`` is False,
    the 24 VALIDATION_METER_COLUMNS are likewise skipped and left None;
    see --skip-validation-meters-sweep. LP 0x50 has no batching (unlike
    LP 6F), so this sweep costs one exchange per validation type — 12
    exchanges for meters this project already reads via Table C-7 (codes
    0x80+, per the spec's own note); it's on by default anyway because
    the redundancy is deliberate (see this module's docstring), but it's
    the priciest of the three sweeps per meter actually obtained, so the
    opt-out exists for constrained links. When ``last_accepted_bill_poll``
    is False, LP48_METER_COLUMNS are likewise skipped and left None; see
    --skip-last-accepted-bill-poll. This one's opt-out exists for a
    different reason than the sweeps: §7.11 explicitly warns some older
    machines don't support LP 0x48 at all, and unlike LP 0x6F's per-meter
    size=0 signal, that failure mode is a genuine SASError on the whole
    exchange — so on such a machine this poll, left on, would abort every
    single cycle's row write, not just leave one field NULL.
    """
    values: dict = {}
    exchanges = 0

    def liveness():
        """WATCHDOG KEEPALIVE FOR AN ATTEMPT, SUCCEEDED OR FAILED.

        THE 2026-11-29 22:0x RESTART LOOP, AND IT IS THE WORST BUG FOUND
        ON THIS PROJECT SO FAR.

        beat() below is called AFTER the try/finally in poll(), so every
        exception path -- every `raise _MeterPollFailure` -- skips it. The
        first poll of a sweep is mandatory: on a cabinet whose long polls
        time out it raises, the sweep aborts, and the cycle feeds the
        watchdog ZERO times. After 60s systemd sent SIGABRT, which does
        not run the teardown, so the play lockout stood until the next
        start gave it back -- then the new run did the same thing. Seven
        restarts in eleven minutes, a cabinet dark for most of each one,
        and the operator watching a machine disable itself while he was
        not touching the gateway.

        The old comment here said "a long sweep keeps the watchdog fed
        while a wedged poller does not". True of a sweep that is slow and
        WORKING. Exactly inverted for a sweep that is slow BECAUSE
        everything times out: the condition that makes a cycle slowest
        was the condition that fed the watchdog least.

        WHAT THE WATCHDOG IS FOR, restated, because that is what decides
        this: catching "a poller alive, holding the serial port, and no
        longer polling". A poller timing out on every long poll IS still
        polling -- it is doing its job, which is to report that this
        cabinet has stopped answering. Restarting it does not fix a
        cabinet that is powered off, in an error state, or being swapped;
        it only loses the report and leaves a lockout standing. A poller
        truly wedged inside a blocking read still reaches no attempt at
        all, so it is still killed.
        """
        _watchdog_notify()

    def beat():
        nonlocal exchanges
        exchanges += 1
        liveness()
        if heartbeat is not None and exchanges % heartbeat_every == 0:
            heartbeat()

    if give_up_optional is None:
        give_up_optional = _never_give_up
    if on_preempted is None:
        on_preempted = _count_nothing

    if give_up_core is None:
        give_up_core = _never_give_up

    def _arm(probe):
        """Hand the transport a give-up hook for ONE long poll.

        Returns (transport, gave_up) where gave_up is a one-element list
        the hook sets to True when it tells the transport to stop. The
        caller clears the hook in a finally and reads gave_up to tell
        "we yielded on purpose" from "the retry budget ran out", which
        are the same exception and need opposite handling.

        TWO TRIGGERS, AND THEY ANSWER DIFFERENT QUESTIONS.

        `probe` is the rate probe: events per second across the sweep so
        far, against the pacing budget. It cannot fire in the sweep's
        first 5 s because a rate over a fraction of a second is noise.

        `burst_preemptions` is a COUNT of consecutive pre-emptions of
        THIS poll. Not a rate, so no floor, so it works at the top of a
        sweep where the rate probe is structurally blind -- which is
        where the 2026-11-16T21:59:02 burst landed and cost 9.617 s.
        """
        transport = getattr(client, "transport", None)
        gave_up = [False]
        if transport is None:
            return None, gave_up
        seen = [0]

        def _hook(_count=on_preempted, _probe=probe):
            # COUNT FIRST, THEN DECIDE. The transport calls this once per
            # §12.3 pre-emption, after the event has been collected, so
            # each call is exactly one event the heartbeat will never
            # see. Counting before asking is what lets the rate probe
            # answer on this call rather than one pre-emption late.
            _count()
            seen[0] += 1
            if seen[0] >= burst_preemptions or _probe():
                gave_up[0] = True
                return True
            return False

        transport.give_up_requeue = _hook
        return transport, gave_up

    def poll(name, fn, *args):
        """One long poll, with §12.4's requeue rather than a failure.

        §12.4: "When the host receives an event response to a long poll, it
        considers the long poll NACKed and REINSERTS THE LONG POLL INTO ITS
        TRANSMIT QUEUE." Not "gives up on it", which is what this did until
        2026-11-06.

        The difference is the whole of acceptance row P7. A customer
        pressing CHANGE and CASHOUT repeatedly -- which the operator has
        watched customers do on purpose, believing it affects the system --
        raises a burst of events, every one of which can pre-empt a long
        poll. Exhaust the transport's reissue budget and the meter read was
        simply lost, and recorded as a fault.

        It is not a fault. Every pre-emption CARRIED A REAL EVENT AWAY: the
        queue is shorter for it and nothing was dropped. So the poll is put
        back and sent again after a heartbeat, and a heartbeat is the right
        thing to do first because a general poll drains one event for one
        byte, where reissuing this long poll drains one for seventy.

        Only when the second attempt is pre-empted too does it become a
        failure -- and even then it is recorded under its own error type,
        so a mashing customer never again looks like a dying cable.
        """
        transport, gave_up = _arm(give_up_optional)
        # MEASURED, NOT PREDICTED. See meter_poll_count at the call site:
        # the reported long-poll count was derived from the sweep's flags
        # four times and was wrong four times. Every client call in this
        # function goes through here, so this is the number.
        if polls_made is not None:
            polls_made[0] += 1
        try:
            result = fn(*args)
        except SASPreempted as first:
            # THE SWEEP YIELDS WHEN THE QUEUE IS BURSTING. Added
            # 2026-11-16 on the operator's instruction: "drain priority
            # must start immediately".
            #
            # §12.4's requeue is right for an ORDINARY pre-emption -- the
            # event was carried away, the queue is shorter, send the poll
            # again. It is wrong once the hook has told the transport to
            # stop, because the retry will be abandoned on its first
            # pre-emption too: two attempts to be told the same thing,
            # with the port held throughout.
            #
            # Abandoning the meter read costs nothing permanent. The
            # meters are CUMULATIVE and the next sweep reads them in
            # full; §12.5.3's game starts are not, and an undrained one
            # is gone. The operator's order is ticket out, then the
            # customer's bets, then meters -- so the meter read is what
            # yields.
            if gave_up[0]:
                raise _MeterPollFailure(name, first) from first
            # §12.4's requeue. Drain cheaply, then send it again.
            beat()
            # `now` IS A PARAMETER, and was not until 2026-11-08.
            #
            # This line read `f"[{now}] ..."` with no `now` anywhere in
            # this function's scope. It is on the §12.4 requeue path, which
            # only runs when a long poll is pre-empted -- so it never
            # executed in any test or any ordinary cycle, and raised
            # NameError the first time a real customer-style button burst
            # drove it. That ENDED TWO SOAKS: 2026-11-08T17:16 (unexplained
            # for a day) and 2026-11-08T22:51, the second one deliberately
            # reproduced with the log attached. See handover §29.
            print(f"[{now}] {name} was pre-empted "
                  f"{first.events_collected} time(s) by real time events "
                  f"(§12.3); requeued per §12.4 after a heartbeat")
            try:
                result = fn(*args)
            except SASPreempted as second:
                raise _MeterPollFailure(name, second) from second
            except SASError as e:
                raise _MeterPollFailure(name, e) from e
        except SASError as e:
            raise _MeterPollFailure(name, e) from e
        finally:
            # ALWAYS, on every path. A hook left armed would answer for
            # the NEXT poll with this one's count, and a money poll must
            # never inherit a meter poll's give-up state.
            if transport is not None:
                transport.give_up_requeue = None
            # AND THE WATCHDOG, HERE RATHER THAN AFTER THE RETURN. See
            # liveness(): this poll is mandatory, so its failure aborts
            # the sweep, and for as long as the keepalive sat below the
            # `return` a cabinet that timed out starved the watchdog into
            # killing a healthy poller every 60 seconds.
            liveness()
        METER_SUPPORT.record_success(name)
        beat()
        return result

    def poll_optional(name, fn, *args):
        # ARM THE ABANDON HOOK FOR THE DURATION OF THIS POLL ONLY.
        #
        # give_up_optional() is checked BETWEEN optional polls, which is
        # too coarse: on 2026-11-13 a Table C-7 chunk was pre-empted 24
        # times and held the port for 19.829s before failing, and drain
        # priority could not engage until it did. The operator: "drain
        # priority should interrupt meter sweep and first focus on ticket
        # out then RTE then if there's room c7."
        #
        # Armed here and cleared in finally, so a mandatory poll -- a
        # ticket, a handpay, a validation answer -- keeps its whole
        # retry budget. That ordering is the whole point: the optional
        # read yields, the money poll does not.
        transport, _gave_up = _arm(give_up_optional)
        # COUNTED HERE TOO. There are TWO helpers, not one: poll() for the
        # money reads that keep their retry budget, poll_optional() for the
        # reads that yield -- and the 39 single meters and the LP 0x48
        # group go through this one. Counting only poll() reported 39 of 79
        # on the first test that looked, which is the same shape of wrong
        # number this change exists to abolish.
        if polls_made is not None:
            polls_made[0] += 1
        try:
            result = _poll_optional(METER_SUPPORT, name, fn, *args)
        finally:
            if transport is not None:
                transport.give_up_requeue = None
            liveness()
        beat()
        return result

    def poll_core(name, fn, *args):
        """A GROUPED MONEY METER. Abandoned mid-sweep ONLY to let the
        drain fast poll engage, and never once it has.

        His rule, 2026-12-05: "Abandon mid sweep grouped money meters to
        let drain-fast-poll engage; after it is engaged, don't defer
        grouped money meters again."

        WHAT THIS IS FOR, and it is narrow. A grouped poll under heavy
        pre-emption holds the wire for seconds -- 9.6s on 2026-11-13,
        while a cashout went to handpay -- and the fast poll rate cannot
        be applied until that sweep ends. Dropping out mid-group applies
        it now. **One cycle, and then the grouped meters are read every
        cycle again**, deferred by nothing: they carry coin in, coin out
        and games played, which every reconciliation window anchors to.

        `give_up_core` is therefore NOT `give_up_optional`. It is armed
        only while the fast poll has not engaged, and only when there is
        a fast poll to engage at all -- with --drain-fast-poll off there
        is nothing to break out for.

        Checked BETWEEN polls, exactly as poll_optional() does: a long
        poll already in flight runs to its answer or its timeout, because
        abandoning a half-read frame is how a misframed link starts.
        """
        if give_up_core():
            raise _MeterSweepAbandoned(name, exchanges)
        return poll(name, fn, *args)

    meters = poll_core("send_meters_10_through_15", client.send_meters_10_through_15)
    values.update({f: getattr(meters, f) for f in METER_FIELDS})

    ticket_meters = poll_core("send_selected_meters(ticket_meters)", client.send_selected_meters, list(TICKET_METER_CODES))
    values.update((c, ticket_meters.meters[code]) for c, code in zip(TICKET_METER_COLUMNS, TICKET_METER_CODES))

    m19 = poll_core("send_meters_11_through_15", client.send_meters_11_through_15)
    values.update(zip(LP19_METER_COLUMNS, (m19.total_coin_in, m19.total_coin_out, m19.total_drop, m19.total_jackpot, m19.games_played)))

    m1c = poll_core("send_extended_meters_group", client.send_extended_meters_group)
    values.update(
        zip(
            LP1C_METER_COLUMNS,
            (
                m1c.total_coin_in,
                m1c.total_coin_out,
                m1c.total_drop,
                m1c.total_jackpot,
                m1c.games_played,
                m1c.games_won,
                m1c.slot_door_opened,
                m1c.power_reset,
            ),
        )
    )

    m18 = poll_core("send_games_since_power_up_and_door_closure", client.send_games_since_power_up_and_door_closure)
    values.update(zip(LP18_METER_COLUMNS, (m18.games_since_power_up, m18.games_since_door_closure)))

    bills = poll_core("send_total_bill_meters", client.send_total_bill_meters)
    values.update(zip(LP1E_METER_COLUMNS, (bills.bills_1, bills.bills_5, bills.bills_10, bills.bills_20, bills.bills_50, bills.bills_100)))

    values[LP2D_METER_COLUMNS[0]] = poll_core(
        "send_total_hand_paid_cancelled_credits", client.send_total_hand_paid_cancelled_credits
    )

    hopper = poll_core("send_current_hopper_status", client.send_current_hopper_status)
    values.update(zip(LP4F_METER_COLUMNS, (hopper.status, hopper.percent_full, hopper.level)))

    if last_accepted_bill_poll:
        # Its own flag, not folded into the always-on group above: unlike
        # LP 0x6F's per-meter size=0 signal, a machine that doesn't support
        # LP 0x48 at all (§7.11 explicitly warns some older ones don't)
        # fails the *whole exchange* -- a genuine SASError/timeout, not a
        # soft per-field skip. Folding it in unconditionally would abort
        # every cycle's row write on such a machine; see --skip-last-
        # accepted-bill-poll.
        bill = poll_optional(
            "send_last_accepted_bill_information", client.send_last_accepted_bill_information
        )
        if bill is None:
            # The docstring above anticipated exactly this: machines that do
            # not implement LP 0x48 ignore it, and aborting on that would end
            # every cycle. NULL the three columns instead.
            for column in LP48_METER_COLUMNS:
                values[column] = None
        else:
            values.update(
                zip(LP48_METER_COLUMNS, (bill.country_code, bill.denomination_code, bill.bill_meter))
            )
    else:
        for column in LP48_METER_COLUMNS:
            values[column] = None

    if full_sweep:
        for lp, column in SINGLE_METER_COLUMNS.items():
            if give_up_optional():
                # Stop HERE, mid-sweep. Everything still unread is left
                # None, which is what a skipped sweep already means.
                for remaining in SINGLE_METER_COLUMNS.values():
                    values.setdefault(remaining, None)
                break
            values[column] = poll_optional(f"send_meter({lp.name})", client.send_meter, lp)
        for column in SINGLE_METER_COLUMNS.values():
            values.setdefault(column, None)
    else:
        for column in SINGLE_METER_COLUMNS.values():
            values[column] = None

    if table_c7_sweep:
        for i in range(0, len(TABLE_C7_EXTENDED_CODES), TABLE_C7_CHUNK_SIZE):
            if give_up_optional():
                for remaining in TABLE_C7_EXTENDED_COLUMNS:
                    values.setdefault(remaining, None)
                break
            chunk_codes = TABLE_C7_EXTENDED_CODES[i:i + TABLE_C7_CHUNK_SIZE]
            chunk_columns = TABLE_C7_EXTENDED_COLUMNS[i:i + TABLE_C7_CHUNK_SIZE]
            chunk_num = i // TABLE_C7_CHUNK_SIZE + 1
            # Alternate 0x6F / 0xAF between consecutive chunks. Both codes
            # read the exact same meter data; the spec provides the second
            # one for precisely this reason (§7.21: "to allow a host to
            # perform consecutive meter polls and still provide a proper
            # implied acknowledgement in accordance with Section 3.1", and
            # the 6.00 revision note "Added long poll AF as alternate 6F
            # meter poll, to allow consecutive meter polls").
            #
            # Why bother: per Table 3.1 a long poll is implicitly ACKed only
            # by a general poll or "a long poll with a different command
            # byte", and §3.2 makes a repeated identical poll an implied
            # NACK meaning "re-send the information you just sent".
            #
            # Calibrate that risk honestly, though. IGT's own test tool ships
            # a canned meter script (sastest.ini [Meter Test]) that fires 41
            # consecutive LP 0x52 polls differing only in their game-number
            # data -- so real machines evidently tolerate same-command-byte
            # runs, or that script would return game 0's meters 41 times and
            # be useless. The honest reading is that 0xAF exists because 0x6F
            # is the one poll *designed* for automated back-to-back use (12
            # meters per poll, ~13 polls to cover Table C-7), not because
            # consecutive polls are broadly unsafe.
            #
            # Alternating costs nothing and is exactly what the spec provides
            # 0xAF for, so it stays -- but treat it as cheap insurance, not
            # as a bug being patched.
            alternate = chunk_num % 2 == 0
            fn = client.send_extended_meters_alternate if alternate else client.send_extended_meters
            chunk_name = (f"send_extended_meters{'_alternate' if alternate else ''}"
                          f"(chunk {chunk_num}/{TABLE_C7_CHUNK_COUNT})")
            # A CABINET WITH NO LP 0x6F AT ALL ANSWERS NOTHING, AND §4.4 SAYS
            # THAT IS CORRECT OF IT.
            #
            # There are two ways a machine can lack Table C-7, and until
            # 2026-11-17 only one of them worked:
            #
            #   it ANSWERS 0x6F and reports every code unsupported (size=0)
            #       -> the sweep completes with 0 of 154, the probation
            #          detector below counts empty sweeps, gives up, and
            #          forces both meter intervals back to every cycle.
            #
            #   it IGNORES 0x6F entirely, which §4.4 REQUIRES of a machine
            #   that does not support a long poll ("the gaming machine will
            #   ignore it", silently)
            #       -> every chunk times out. As a mandatory poll that
            #          aborted the whole cycle, so NO meter row was written
            #          at all -- not a degraded row, nothing -- and
            #          sweep_completed was never True, so the detector never
            #          ran and the fallback never fired. Measured: twelve
            #          cycles, twelve poll_errors, ZERO rows in
            #          meters_history, c7_supported still None.
            #
            # The second is the spec-mandated behaviour, so it was the more
            # likely one, and it took the money meters down with it: the
            # core polls had already succeeded earlier in the cycle and
            # their values were discarded with the row.
            #
            # So a timeout on a chunk this cabinet has NEVER answered is
            # treated as "C-7 is not here": the remaining columns go NULL,
            # the sweep ends, and the cycle completes normally so the
            # detector below sees an empty sweep and can decide.
            #
            # A chunk that HAS answered before is the opposite case and
            # keeps the old behaviour exactly -- silence from a poll the
            # cabinet has proven it supports is the LINK, not the feature
            # set, and that must still abort the cycle and start the gap
            # clock. That distinction is METER_SUPPORT's whole job.
            try:
                result = poll(chunk_name, fn, list(chunk_codes))
            except _MeterPollFailure as chunk_failure:
                if (isinstance(chunk_failure.original, SASTimeoutError)
                        and not isinstance(chunk_failure.original, SASPreempted)
                        and not METER_SUPPORT.is_known_good(chunk_name)):
                    for remaining in TABLE_C7_EXTENDED_COLUMNS:
                        values.setdefault(remaining, None)
                    print(f"[{now}] {chunk_name} has never answered and "
                          "answered nothing now: treating LP 0x6F as "
                          "unsupported on this cabinet (§4.4), not as a dead "
                          "link. The cycle continues; the probation check "
                          "decides whether to stop sweeping.")
                    break
                raise
            # .get(), not [] -- a code absent from result.meters means the
            # machine answered normally but reported that specific meter as
            # unsupported (size=0, §7.21b), not a failure. That's a known
            # absence, correctly NULL, and must not raise: send_extended_meters()
            # silently drops unsupported codes rather than erroring on them
            # (see its own docstring), and almost no real EGM implements every
            # one of Table C-7's ~154 codes, so treating an unsupported single
            # meter as a whole-chunk failure would make this sweep unusable on
            # real hardware -- only a genuine SASError (timeout, checksum
            # failure, garbled response) aborts the cycle, same as everywhere
            # else in this function.
            values.update((column, result.meters.get(code)) for column, code in zip(chunk_columns, chunk_codes))
            # THE DECLARED CAPACITIES, which this sweep has always received
            # and always thrown away. Collected across every chunk; the
            # caller stores them against the open epoch.
            if c7_sizes is not None:
                c7_sizes.update(getattr(result, "sizes", None) or {})
    else:
        for column in TABLE_C7_EXTENDED_COLUMNS:
            values[column] = None
    if c7_said is None:
        c7_said = {}
    if c7_from_fallback is None:
        c7_from_fallback = set()
    if c7_money_fallback:
        # THE MONEY, WHEN LP 0x6F IS NOT THERE TO CARRY IT.
        #
        # Set when decide_c7_support() has ruled the cabinet out, OR
        # while C-7 has not yet been verified against the full meter
        # sweep on THIS machine. Never by --skip-table-c7-sweep: that
        # flag is an operator choosing to spend less wire time, and
        # spending it here instead would defeat the choice. Operator,
        # 2026-11-28: "fallback only. Only if EGM doesn't provide c7
        # table", and "only after verifying that C7 table is matching
        # the full meters, then we can use C7."
        #
        # Six LP 0x2F exchanges for 60 meters. They write the SAME
        # c7_* columns the sweep above would have written, so nothing
        # downstream has to know which transport answered -- and a
        # meter this cabinet does not implement stays NULL either way.
        for i in range(0, len(C7_FALLBACK_METER_CODES),
                       C7_FALLBACK_CHUNK_SIZE):
            if give_up_optional():
                break
            codes = C7_FALLBACK_METER_CODES[i:i + C7_FALLBACK_CHUNK_SIZE]
            columns = C7_FALLBACK_COLUMNS[i:i + C7_FALLBACK_CHUNK_SIZE]
            n = i // C7_FALLBACK_CHUNK_SIZE + 1
            result = poll(f"send_selected_meters(c7 fallback {n})",
                          client.send_selected_meters, list(codes))
            if result is None:
                continue      # unsupported here too; the NULLs stand
            for column, code in zip(columns, codes):
                # WHEN BOTH RAN, KEEP BOTH. In the provisional period C-7
                # and this fallback read the SAME 60 meters by two
                # different long polls, which is the only chance this
                # system gets to check those 60 against anything at all:
                # the eight single-meter overlaps cannot reach them.
                # Operator, 2026-11-28: "until meters move, c7 and it's
                # fallback both will work together, once cross check is
                # successful, c7 only."
                if table_c7_sweep and values.get(column) is not None:
                    c7_said[column] = values[column]
                values[column] = result.meters.get(code)
                c7_from_fallback.add(column)

    if validation_meters_sweep:
        for vt in VALIDATION_METER_TYPES:
            if give_up_optional():
                for column in VALIDATION_METER_COLUMNS_FLAT:
                    values.setdefault(column, None)
                break
            result = poll(f"send_validation_meters({vt.name})", client.send_validation_meters, vt)
            total_col, amount_col = VALIDATION_METER_COLUMNS[vt]
            values[total_col] = result.total_validations
            values[amount_col] = result.cumulative_amount_cents
    else:
        for column in VALIDATION_METER_COLUMNS_FLAT:
            values[column] = None

    return values


AFT_CASHOUT_REQUEST = 0x6A       # §8.7, AFT request for host cashout
AFT_WIN_CASHOUT_REQUEST = 0x6B   # §8.7, AFT request for host to cash out a win


def _current_asset_number(conn: sqlite3.Connection) -> int:
    """The asset number of the machine this gateway is on, or 0.

    Read at interrogation and stored on the open epoch, so no extra poll
    is needed. Returns 0 when there is none -- a cabinet that reports no
    asset number, or an epoch opened before one was typed in -- and the
    caller must treat 0 as "do not send", because §8.3 rejects it with
    0x93 rather than ignoring it.
    """
    try:
        row = conn.execute(
            "SELECT asset_number FROM machine_epochs "
            "WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return 0
    if not row or row[0] is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


def _decline_aft_cashout(client, conn: sqlite3.Connection, now: str,
                         exception_code: int, state=None,
                         monotonic_fn=time.monotonic) -> None:
    """Answer §8.7's 0x6A with an all-zeros LP 0x72: "not by AFT, use your
    own means."

    WHAT THIS IS WORTH, measured on the wire 2026-10-28 with nothing
    answering. Cashout on this cabinet is a THREE-STAGE LADDER and only the
    middle stage is in the migration spec:

        0x6A  AFT request for host cashout     8 repeats over   7.652 s
        0x57  system validation request       10 repeats over   9.796 s
        0x51  handpay is pending              then every      15.248 s
        button press -> handpay                               17.884 s

    So the machine falls through to the ticket path on its own -- stage 1 is
    not a dead end -- but EVERY CASHOUT BURNS ABOUT EIGHT SECONDS THERE,
    with a fully stocked validation pool and nothing wrong. A player presses
    cash out and watches a dead screen before the ticket even begins. They
    press again, and then they call somebody.

    §8.7 permits exactly this answer: "all amounts may be set to zero to
    instruct the gaming machine to perform the cashout by whatever other
    means are available."

    IT MOVES NO MONEY. Every amount is zero; this is a decline, not a
    transfer. That matters here because this poller is otherwise forbidden
    from touching money at all.

    AND IT ADDS NO DEPENDENCY, which is the real argument. If the gateway is
    down, stage 1 times out after ~8 s and the machine proceeds exactly as
    it does today. That is the opposite of stage 2, where a missing answer
    CAUSES a handpay. So this is upside when the gateway is up and costs
    nothing when it is not.

    OFF BY DEFAULT, and per-model. examples/host_cashout.py (not
    mirrored) measured a
    denied cashout on an EGT Premier WITH NO PRINTER producing a handpay
    inside two minutes: with no printer, "whatever other means are
    available" is an attendant. On such a cabinet this makes things worse,
    faster. The ladder above is this cabinet's; check it per model before
    enabling anywhere.
    """
    try:
        # THE ASSET NUMBER IS NOT OPTIONAL, EVEN ON A DECLINE.
        #
        # 2026-11-14, the operator's rig: every decline came back
        # "transfer status 0x93", which Table 8.3e defines as "asset
        # number zero or does not match". This call left asset_number at
        # its default of 0, so the machine rejected the §8.7 decline --
        # the cashout then fell through to the ticket path on the
        # machine's own timeout, which is why it still worked and why the
        # failure was easy to miss.
        #
        # A rejected decline buys none of the ~8s it exists to save. The
        # machine's own asset number is read at interrogation and stored
        # on the open epoch, so it is already here.
        # ONE DECLINE AT A TIME. The cabinet re-raises 0x6A about once a
        # second while it works through the decline it already has, and
        # answering each repeat gets transfer status 0xC0 -- "not compatible
        # with current transfer in progress". Those exchanges cannot speed
        # anything up and they spend long-poll slots during a cashout.
        if state is not None and state.aft_decline_pending_since is not None:
            waited = monotonic_fn() - state.aft_decline_pending_since
            if waited < AFT_DECLINE_PENDING_TIMEOUT_S:
                print(f"[{now}] 0x{exception_code:02X} again while a decline "
                      f"has been pending {waited:.1f}s. Not sending another: "
                      f"the cabinet would answer 0xC0 (not compatible with "
                      f"the transfer in progress) and nothing would move.")
                return
            # A 0x69 that never came. Say so -- §8.8 has the cabinet
            # reissuing it every 15 s until acknowledged, so silence here is
            # itself a finding.
            print(f"[{now}] a decline has been pending {waited:.1f}s with no "
                  f"exception 0x69. Allowing another; if this repeats, the "
                  f"completion exception is not arriving and §8.8 says it "
                  f"should.")
            state.aft_decline_pending_since = None
        asset = _current_asset_number(conn)
        if not asset:
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, f"decline_aft_cashout(0x{exception_code:02X})",
                 "NoAssetNumber",
                 "no asset number on the open epoch, so a decline would be "
                 "rejected with 0x93 (asset number zero or does not match). "
                 "Not sent; the machine falls through to its own cashout on "
                 "its timeout, which costs the ~8s this flag exists to save.",
                 current_epoch_id(conn)))
            _safe_commit(conn, now)
            return
        result = client.aft_transfer_funds(
            transfer_code=AFT_TRANSFER_CODE_FULL_ONLY,
            transaction_index=0x00,
            transfer_type=int(AftTransferType.IN_HOUSE_FROM_GAMING_MACHINE_TO_HOST),
            cashable_amount=0,
            restricted_amount=0,
            nonrestricted_amount=0,
            asset_number=asset,
            transaction_id=f"DECLINE{int(time.time())}",
        )
    except SASError as e:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, f"decline_aft_cashout(0x{exception_code:02X})",
             type(e).__name__, str(e),
             current_epoch_id(conn)))
        _safe_commit(conn, now)
        print(f"[{now}] could not decline the AFT cashout request: {e}. "
              f"The machine will time out stage 1 on its own in ~8s and "
              f"carry on, so this is slow rather than broken.")
        return
    conn.execute(
        "INSERT INTO lab_auto_actions (occurred_at, action, detail, outcome, "
        "epoch_id) VALUES (?, ?, ?, ?, "
        "(SELECT id FROM machine_epochs WHERE ended_at IS NULL "
        "ORDER BY id DESC LIMIT 1))",
        (now, "decline_aft_cashout",
         f"0x{exception_code:02X}: all-zeros LP 0x72 (§8.7)",
         f"status 0x{int(getattr(result, 'transfer_status', 0) or 0):02X}"))
    _safe_commit(conn, now)
    status = int(getattr(result, "transfer_status", 0) or 0)
    # 0x40 is "transfer pending": accepted, and the cabinet will report
    # completion with exception 0x69. 0xC0 means one was ALREADY in
    # progress, which the guard above should now prevent -- but if it is
    # ever seen, the right response is still to stop sending.
    if state is not None and status in (0x40, 0xC0):
        state.aft_decline_pending_since = monotonic_fn()
    print(f"[{now}] declined the AFT cashout request (§8.7 all-zeros LP "
          f"0x72). The machine goes straight to its own cashout means "
          f"instead of burning ~8s waiting for a host that is not there.")


GAME_STARTED = 0x7E


def _check_stream_continuity(conn: sqlite3.Connection, now: str,
                             state: "PollState", fields: dict | None) -> None:
    """§12.5.3's arithmetic, on every game start, while it is happening.

    THE ONE CHECK THAT NEEDS NO METERS. §12.5.3 places the coin-in meter
    inside the game-start event, AFTER the wager, so two consecutive starts
    must differ by exactly the later one's wager:

        this.total_coin_in - previous.total_coin_in == this.wager_cents

    When they differ by more, a game start went missing in between, and the
    excess is how much was wagered in it. The stream audits itself.

    WHY THIS RUNS LIVE RATHER THAN IN A REPORT. rte_reconcile.py has had
    this arithmetic since it was written, and on 2026-11-06 it found nine
    lost game starts in the operator's session -- THREE HOURS LATE, because
    nothing ran it until he asked by hand. The soak report showed the
    start/end gap climbing and nothing that explained it.

    The operator's requirement is that extended meters and RTE must match
    unless the gateway lost communication. This is how a gateway knows the
    moment they stop matching, instead of finding out from a post-mortem.

    A NOTE ON WHAT IT CANNOT SEE. A gateway restart or a dead cable breaks
    the chain legitimately -- play continues while nobody is polling -- and
    the next start after the gap will look like a loss. The caller resets
    the chain on a comms gap for exactly that reason, so a run that spans
    one does not cry wolf.
    """
    if not fields:
        return
    coin_in = fields.get("total_coin_in")
    wager = fields.get("wager_cents")
    if coin_in is None:
        return

    previous, previous_at = state.last_game_start_coin_in, state.last_game_start_at
    state.last_game_start_coin_in = coin_in
    state.last_game_start_at = now
    if previous is None or wager is None:
        return

    # §12.5.3's meter only ever rises. A fall is a RAM clear or a bad read,
    # not a lost event, and reporting it as one would be a false alarm on
    # the day a technician clears the machine.
    if coin_in < previous:
        state.last_game_start_coin_in = coin_in
        return

    unexplained = (coin_in - previous) - wager
    if unexplained <= 0:
        return

    state.stream_gaps += 1
    state.gaps_this_cycle += 1
    state.stream_credits_lost += unexplained
    conn.execute(
        "INSERT INTO stream_gaps (detected_at, previous_at, previous_coin_in, "
        "this_coin_in, this_wager, unexplained_credits, epoch_id) "
        "VALUES (?,?,?,?,?,?,?)",
        (now, previous_at, previous, coin_in, wager, unexplained,
         state.epoch_id))
    _safe_commit(conn, now)
    # SPINS, NOT CREDITS. The operator, 2026-11-09: "I would like to know
    # how many spins were undetected." A credit figure is the money, which
    # the meters already have; the SPIN count is what is missing from the
    # player's history, and it is the thing a CMS cannot reconstruct.
    #
    # Exact only while the bet is unchanged across the gap -- the missing
    # spins are missing, so their wagers are unknown and this cabinet's
    # own last wager is the only divisor available. Labelled as an
    # estimate rather than dressed up as a count.
    spins = (unexplained / wager) if wager else 0
    spin_note = (f" ~{spins:.0f} spin(s) at {wager}/spin"
                 + ("" if spins == int(spins) else
                    " — NOT a whole number, so the bet changed inside the gap")
                 if wager else "")
    print(f"[{now}] ** STREAM GAP: coin in rose {coin_in - previous} but this "
          f"game wagered {wager}; {unexplained} credits unaccounted for,"
          f"{spin_note}. "
          f"A game start went missing between {previous_at} and now. "
          f"({state.stream_gaps} gap(s), {state.stream_credits_lost} credits "
          f"this run.)")


def _dispatch_exception(
    client, conn: sqlite3.Connection, now: str, exception_code: int, *,
    source: str = "cycle", state: "PollState | None" = None,
    fields: dict | None = None
) -> None:
    """Record one general-poll exception, then act on it if it is actionable.

    Extracted so that a heartbeat poll taken mid-sweep is handled exactly
    like the cycle's own poll -- an exception found while draining the queue
    is not a lesser exception, and a second copy of this dispatch would be a
    place for the two to drift apart.

    EVERY exception is recorded, not only the five this tool acts on. The
    reason is concrete: an 18-hour soak produced a cluster of 81 core-meter
    timeouts and a 116-second stall, and nothing in the database explained
    either. The explanation was in the machine's own event log, read off its
    screen afterwards -- a technician had the slot door open for most of the
    run and entered the attendant menu twice. The poller had been told all of
    that over the wire, as exceptions 0x11, 0x12, 0x82 and 0x83, and had
    thrown it away because it only cared about tickets and cashouts.

    A failure log without the machine's own state beside it cannot be read.
    Recording the rest costs one row per event and turns "the loop stalled,
    investigate" into "the door was open".

    THE ONE EXCEPTION TO "EVERY EXCEPTION IS RECORDED" is a byte stream that
    is not exceptions at all. See note_general_poll_code(): a window holding
    UNASSIGNED_CODES_BEFORE_FRAMING_FAULT unassigned codes is a misframed
    link, and on 2026-11-30 sixty such bytes were filed as events and
    drained to the CMS. Nothing in that window is filed and nothing in it is
    acted on, because acting on a misread byte is how a gateway resets a
    handpay or stamps a ticket on the strength of noise.
    """
    # RTE FIRST, BECAUSE IT IS A DIFFERENT FAULT WITH A DIFFERENT FIX.
    #
    # A general poll answering with this client's own ADDRESS is not garbage
    # and not a wire problem: it is the address byte of a Table 12.5 frame,
    # i.e. real time event mode left on in the cabinet. rte_looks_stuck()
    # has detected exactly this since 2026-11-02 -- but only inside
    # recover_stuck_rte(), which runs at STARTUP. A cabinet that enters RTE
    # mid-run was never recovered.
    #
    # And on 2026-11-30 the framing quarantine below made that worse rather
    # than better. It fired on `0x01 0x01 0x01`, reported "this is a
    # misframed link ... check the wire", and DISCARDED the polls -- on a
    # cabinet whose wire was fine and whose mode LP 0x0E would have fixed in
    # one exchange. Telling an operator to check a healthy wire is the exact
    # misdiagnosis that cost that day; shipping one in the fix for it is
    # worse.
    #
    # Worse still, discarding general polls discards 0x67 TICKET INSERTED
    # with them, so ticket-in cannot work while the quarantine holds. That
    # is a floor-critical path, which is why this branch comes first and
    # recovers instead of refusing.
    # isinstance, not `is not None`: a caller may pass a stand-in whose
    # every attribute answers (the test harness does), and int() on that
    # raises TypeError from inside the one dispatch every exception passes
    # through. A diagnostic that raises while recording a fault turns one
    # problem into two -- the same rule _record_poll_error() is built on.
    address = getattr(client, "address", None)
    if not isinstance(address, int):
        address = None
    if (state is not None and address is not None
            and rte_looks_stuck(int(exception_code), address)):
        if not state.rte_recovery_attempted:
            state.rte_recovery_attempted = True
            try:
                outcome, _probed = recover_stuck_rte(client, address)
            except Exception as e:  # noqa: BLE001 - never crash the dispatch
                outcome = (f"the recovery attempt itself failed "
                           f"({type(e).__name__}: {e})")
            # ASK THE CYCLE FOR THE ESCAPE; DO NOT DO IT HERE.
            #
            # LAB-PENDING 19's last open tail. Until now this was the end of
            # it: one LP 0x0E, and if the flood pre-empted it the cabinet
            # stayed in real time event mode until somebody restarted the
            # poller, where the startup escape would finally clear it. The
            # cure for the flood is the brief lockout the operator ruled on
            # -- "The lockup will be momentarily; so it doesn't hurt
            # anything" -- and the mechanism is identical to startup's.
            #
            # IT IS A FLAG AND NOT A CALL, deliberately. This is the one
            # function every exception passes through and the one that must
            # never raise: "a diagnostic that raises while recording a fault
            # turns one problem into two". A lock, a long poll and a release
            # belong in the cycle, beside the other lockouts, where a
            # failure has somewhere to be reported. The cycle also bounds it
            # (RTE_MIDRUN_ESCAPE_COOLDOWN_S), which a hot-path call site
            # could not.
            if framing_is_stuck(outcome):
                state.rte_escape_wanted = True
            detail = (
                f"the general poll answered 0x{int(exception_code):02X}, "
                f"which is this client's own address: real time event mode "
                f"is ON in the cabinet and the byte is a Table 12.5 address, "
                f"NOT a wire fault and NOT an exception. Recovering with "
                f"LP 0x0E rather than discarding: {outcome}. Nothing from "
                "this poll is filed or acted on -- a Table 12.5 address byte "
                "is not an event."
                + (" STILL STUCK: asking this cycle for a brief play lockout "
                   "so LP 0x0E 00 can land (LAB-PENDING 19)."
                   if state.rte_escape_wanted else ""))
            print(f"[{now}] {detail}")
            _record_poll_error(conn, now, "general_poll",
                               "RealTimeEventModeStuckMidRun", detail)
        elif not state.rte_escape_exhausted_reported:
            # A LATER STUCK BYTE, AND IT USED TO BE DISCARDED IN SILENCE.
            # The guard above is once per RUN, so every stuck byte after
            # the first one fell straight to this `return` -- no row, no
            # line, nothing. A cabinet stuck for an hour looked exactly
            # like a quiet one. Now it asks for the escape, and the cycle's
            # cooldown is what stops that becoming a lockout per cycle.
            state.rte_escape_wanted = True
        return

    # BEFORE the count, the row, and every action below it. Every code goes
    # through the window including NONE, because a run of clean idle polls is
    # what clears the fault.
    if state is not None and note_general_poll_code(state, int(exception_code)):
        if not state.framing_fault_reported:
            state.framing_fault_reported = True
            seen = " ".join(f"0x{c:02X}" for c in state.recent_poll_codes)
            retracted, drained = _retract_misframed_events(conn, state)
            undone = ""
            if retracted:
                undone = (
                    f" RETRACTED {retracted} row(s) already filed from this "
                    "window, before the pattern was detectable -- on "
                    "2026-11-30 one of them was 0x81, which decodes as a "
                    "hopper fault on a cabinet with no hopper.")
            if drained:
                undone += (
                    f" {drained} row(s) from this window had ALREADY been "
                    "sent to the server and cannot be unsaid from here; the "
                    "CMS holds events this gateway has since disowned.")
            detail = (
                "the general poll is returning UNASSIGNED exception codes "
                f"({seen}). Table A-1 defines 0x00 and then 0x11 upward, so a "
                "conforming cabinet cannot send these: this is a misframed "
                "link, not a stream of events. DISCARDING these polls instead "
                "of recording them -- they would otherwise reach the server as "
                "real machine events. Nothing here is acted on either. Check "
                "the wire: run wire_diagnostics with the SAS cable UNPLUGGED "
                "first, and every count must read zero." + undone)
            print(f"[{now}] {detail}")
            _record_poll_error(conn, now, "general_poll", "FramingFault", detail)
        return

    if exception_code != ExceptionCode.NONE:
        if state is not None:
            # The numerator for the headroom figure below. Counted here
            # rather than at the drain so that a heartbeat's own events and
            # an interleaved one are weighed the same -- they cost the same
            # poll slot, which is the resource being measured.
            state.events_this_cycle += 1
            if int(exception_code) == BUFFER_OVERFLOW_EXCEPTION:
                state.overflows_this_cycle += 1
            # AN ATTENDANT'S DECISION IS A SEPARATE CONDITION FROM
            # THIS GATEWAY'S, and this comment used to say it OUTRANKED
            # ours, which was the wrong model.
            #
            # It said the play lockout must never send LP 0x02 to a
            # cabinet somebody has taken out of service, because
            # send_startup() re-enables a machine disabled "by any other
            # means" and a start-up on a timer would put it back on the
            # floor against them. **The operator measured it on
            # 2026-12-05 and it is false:** "LP 0x02 doesn't clear the
            # attendant's lockout state (reserved). Reserve also survives
            # a machine reboot." LP 0x01/0x02 are the HOST disable and
            # nothing else, so our start-up takes nothing from them.
            # §7.4's "any other means" means other HOST-side means.
            #
            # THE FLAG IS STILL NEEDED, for three things that are all
            # true -- the reserve row below, the NOTE
            # release_c7_play_lockout() prints once so a cabinet that
            # stays unplayable after our LP 0x02 is explained, and
            # arm_c7_play_lockout()'s skip, which is about a cabinet
            # already being quiet rather than about rank (LAB-PENDING 18).
            # It is NOT a reason to withhold a start-up, and nothing here
            # may become one again.
            #
            # Sticky for the run, which is unchanged: SAS gives us no
            # "back in service" event to clear it with.
            if int(exception_code) == ATTENDANT_OUT_OF_SERVICE_EXCEPTION:
                already = state.attendant_out_of_service
                state.attendant_out_of_service = True
                # THE RESERVE ROW, which is what the server's reminder
                # reads. Asked for repeatedly by the other agent from
                # 2026-12-02: `note_reserve()` existed with no caller, so
                # the reserve PAUSE worked and no `reserve_on` row was
                # ever written -- their `reserve_long` sweep had nothing
                # to read, and it was the only thing between the operator
                # and the reminder he asked for.
                #
                # ONLY ON THE TRANSITION, not on every repeat of the
                # exception: a cabinet can announce it more than once and
                # a reminder counts rows.
                #
                # There is no `reserve_off` here, and that is his ruling:
                # *"A reserve left standing too long is the SERVER's
                # reminder to raise, from the reserve_on row, not a close
                # here."* SAS gives the gateway no "back in service"
                # event, so it does not claim one.
                if not already:
                    try:
                        import play_sessions
                        if play_sessions.snapshot_fields(conn):
                            play_sessions.note_reserve(
                                conn,
                                snap=play_sessions.snapshot_from_current(conn),
                                occurred_at=now, on=True,
                                epoch_id=play_sessions.current_epoch(conn),
                                credit=play_sessions.latest_credit(conn),
                                now=now)
                    except Exception:                       # noqa: BLE001
                        # Bookkeeping beside a machine event. A fault here
                        # costs the row and nothing else, the same rule
                        # every other ledger call site follows.
                        pass
        # THE EPOCH FROM `state` WHERE THERE IS ONE, which is the value the
        # meter rows of this cycle carry, so an event and the meters around
        # it agree. `state` is optional on this function (a heartbeat can
        # dispatch an exception without it), and then the epoch is looked
        # up from the database rather than left blank -- the same source
        # `current_epoch` reads.
        if state is not None:
            event_epoch = state.epoch_id
        else:
            # The import is HERE and not above because the module-level
            # name is bound only inside the guarded blocks further up this
            # function: reaching for it at this level raised NameError on
            # exactly the path this branch exists for (`state` unset),
            # which is the heartbeat's. sys.modules makes the repeat free.
            import play_sessions as _ps
            event_epoch = _ps.current_epoch(conn)
        cur = conn.execute(
            "INSERT INTO machine_events (occurred_at, exception_code, description, "
            "source, rte_fields, epoch_id) VALUES (?, ?, ?, ?, ?, ?)",
            (now, int(exception_code), describe_exception(int(exception_code)), source,
             json.dumps(fields, sort_keys=True) if fields else None,
             event_epoch),
        )
        # ACCUMULATE THE RTE WAGER AND WIN, if sessions are on. Operator,
        # 2026-12-02: "Let's accumulate RTE wager and win into the
        # segment." It must happen HERE, beside the machine_events insert,
        # because this row is pruned at 72 h while the segment it belongs
        # to lives 30 days -- so the total has to be taken while the
        # payload is still in hand. Uses the fields already decoded above;
        # no poll, no second decode. No-ops when --play-sessions is off,
        # and it cannot raise.
        import play_sessions
        play_sessions.note_rte_event(conn, int(exception_code), fields, now)
        # BILL IN. The exception IS the outcome here: a bill has no
        # completion table of its own, which is exactly why bill-in and
        # jackpot were the two movements that existed nowhere durable --
        # machine_events is pruned at 72 h.
        _ledger_bill_in(conn, int(exception_code), fields, now)
        _safe_commit(conn, now)
        # Remembered only so a framing fault detected a byte or two later
        # can retract it; see _retract_misframed_events().
        if state is not None and cur.lastrowid is not None:
            state.recent_event_rows.append(
                (int(exception_code), int(cur.lastrowid)))
            del state.recent_event_rows[:-FRAMING_FAULT_WINDOW]

    # A meter-reset announcement is noted for maintain_epoch() rather than
    # acted on here: this runs inside the general poll, before the cycle's
    # meters have been read, and an epoch opened now would be the epoch the
    # pre-clear readings land in.
    if state is not None and int(exception_code) in CLEAR_ANNOUNCED_BY:
        state.clear_announced_at = now
        print(f"[{now}] the machine announced a meter reset "
              f"(0x{int(exception_code):02X}); a new epoch opens with this "
              "cycle's meters.")

    if int(exception_code) == GAME_STARTED and state is not None:
        # Before anything else: the stream's own arithmetic, on every start.
        _check_stream_continuity(conn, now, state, fields)

    if exception_code == ExceptionCode.TICKET_INSERTED:
        _capture_ticket_in(client, conn, now, state)
    elif exception_code == ExceptionCode.TICKET_TRANSFER_COMPLETE:
        _capture_ticket_in_completion(
            client, conn, now,
            stamp_query=state is not None and state.server_ticket_authority)
    elif exception_code in (ExceptionCode.CASH_OUT_TICKET_PRINTED, ExceptionCode.HANDPAY_VALIDATED):
        _drain_ticket_out_history(client, conn, now)
    elif exception_code == ExceptionCode.SYSTEM_VALIDATION_REQUEST:
        _handle_cashout_request(client, conn, now)
    elif int(exception_code) == 0x69:
        _acknowledge_aft_transfer(client, conn, now, state=state)
    elif (int(exception_code) in (AFT_CASHOUT_REQUEST, AFT_WIN_CASHOUT_REQUEST)
          and state is not None and state.decline_aft_cashout):
        _decline_aft_cashout(client, conn, now, int(exception_code),
                             state=state)
    elif int(exception_code) == 0x3C:
        # "Operator changed options" -- the ONLY in-band signal that this
        # cabinet's configuration has moved, a denomination among the things
        # it covers. It was recognised in the description table and dispatched
        # nowhere, which meant a denomination change could happen with nothing
        # in the database marking when: every credit figure after it wrong by
        # a factor, and no way to find the boundary afterwards.
        #
        # Deferred rather than acted on here, exactly like the comms-restored
        # interrogation: re-reading the configuration is ~150 long polls and
        # this dispatcher can be running from inside a meter sweep.
        if state is not None:
            state.options_change_pending = now
            print(f"[{now}] exception 0x3C: the operator changed options. "
                  "Re-reading the machine's configuration after this cycle's "
                  "sweep -- a denomination change makes every credit figure "
                  "before and after it incomparable.")
    elif exception_code == ExceptionCode.HANDPAY_PENDING:
        _capture_handpay(client, conn, now, state)
    elif exception_code == ExceptionCode.HANDPAY_RESET:
        # Somebody turned the key, or our own LP 0x94 landed. Either way the
        # lockup is gone and the clock must stop, or the next cycle would
        # "reset" a handpay that no longer exists.
        if state is not None:
            state.handpay_pending_since = None


def interrogate(client, conn: sqlite3.Connection, state: "PollState", now: str,
                *, reason: str, gap_seconds: float | None = None,
                heartbeat=None, monotonic_fn=time.monotonic,
                on_identity_known=None) -> int:
    """Everything the machine will tell us about itself, in one pass.

    Run on first connect and whenever the link has been down long enough for
    somebody to have moved the cable (DEFAULT_COMMS_GAP_SECONDS). The
    question it answers is not "what did we miss" -- events lost to a gap are
    gone and §2.2.1 says so -- but "is this the same machine, configured the
    same way, as the one that was answering before".

    IT MUST BE HEARTBEAT-DRIVEN, and that is not a detail. On the lab cabinet
    this pass is ~150 long polls at the 88 ms each a 73-poll sweep measured,
    which is thirteen seconds of not draining the exception queue -- longer
    than the queue takes to overflow on a machine being played. An
    interrogation that ran without draining would cause exactly the loss it
    exists to detect, and would do it silently, at the moment its output is
    most trusted.

    Every poll is individually optional. §4.4 lets a machine ignore a long
    poll it does not implement, and a cabinet that answers nothing here has
    still been interrogated -- the row records what it refused, which is
    itself a fact about the machine.
    """
    started = monotonic_fn()
    identity = read_identity(client)
    state.identity = identity
    state.cycles_since_identity = 0

    previous = conn.execute(
        "SELECT serial_number, asset_number, sas_version FROM machine_epochs "
        "WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    changed = None
    if previous is not None:
        changed = identity_changed(
            {"serial_number": previous[0], "asset_number": previous[1],
             "sas_version": previous[2]}, identity)

    if previous is None:
        # Nothing to compare against yet. The baseline has to be written here
        # or the NEXT interrogation has nothing to detect a swap against --
        # which is the whole purpose, and was this function's first bug.
        state.epoch_id = open_epoch(
            conn, now, "first_seen", identity,
            f"first interrogation ({reason})")
        print(f"[{now}] epoch {state.epoch_id} opened (first_seen): "
              f"serial {identity.get('serial_number')} "
              f"asset {identity.get('asset_number')}")
    elif changed and changed[0] == "machine_changed":
        state.epoch_id = open_epoch(
            conn, now, "machine_changed", identity,
            f"after {reason}: {changed[1]}")
        print(f"[{now}] *** DIFFERENT MACHINE after {reason}: {changed[1]}")
        print(f"[{now}] epoch {state.epoch_id} opened. Meters from here belong "
              "to the new cabinet; nothing before this line does.")
    elif reason == "comms_restored":
        state.epoch_id = open_epoch(
            conn, now, "comms_restored", identity,
            f"link down {gap_seconds:.0f}s; same machine answered on recovery"
            if gap_seconds else "link restored")
        print(f"[{now}] epoch {state.epoch_id} opened (comms_restored): same "
              f"machine, but {gap_seconds:.0f}s of events are unrecoverable "
              "(§2.2.1) so continuity is broken here.")

    if heartbeat:
        heartbeat()

    # THE IDENTITY IS SETTLED HERE, AND NOTHING AFTER THIS NEEDS THE
    # CABINET DARK. Operator, 2026-11-29: "The verdict needs three fields
    # (serial, asset, sas_version) from one short exchange... Read
    # identity first, restore, release play, then finish interrogating -
    # is correct."
    #
    # This reverses his earlier ruling, which was that the lockout covers
    # the whole interrogation because "the identity has to be READ before
    # it can be trusted". It still does -- read_identity() above is that
    # read, and the epoch comparison that follows it is what decides
    # whether this is the same machine. What changes is that the ~46s of
    # game descriptions after this line no longer wait behind a decision
    # that has already been taken. Measured on asset 246: 47.2s of
    # lockout, 1.4ms of it the verdict.
    #
    # The callback restores the stored verdict and gives play back. It
    # does NOTHING when there is no stored verdict -- then the lockout
    # runs on to its own bound, which is the operator's rule unchanged:
    # "otherwise lockup will continue until c7 verdict is reached."
    #
    # Wrapped, because an interrogation that died trying to UNLOCK a
    # cabinet would leave it locked -- the one outcome worse than locking
    # it for 47s.
    # FILE A HELD VERDICT FIRST, then offer the early release.
    #
    # Order matters and it is the whole point: the hook calls
    # restore_c7_verdict(), which reads the c7_verdicts table. A verdict
    # earned minutes ago but unfiled for want of a key is invisible to it.
    # Filing it here -- the first moment the key exists -- is what turns
    # "38.7s of lockout on every reconnection for ever" into "38.7s once".
    #
    # Wrapped for the same reason as the hook below: a bookkeeping write
    # must never be the reason a cabinet stays locked out.
    try:
        flush_c7_verdict(conn, state, now)
    except Exception as e:                          # noqa: BLE001
        print(f"[{now}] could not file the held Table C-7 verdict "
              f"({type(e).__name__}: {e}); it will be earned again on the "
              "next connection.", file=sys.stderr)
        _record_poll_error(conn, now, "c7_verdict", "VerdictFlushFailed",
                           f"{type(e).__name__}: {e}")

    if on_identity_known is not None:
        try:
            on_identity_known(identity)
        except Exception as e:                      # noqa: BLE001
            print(f"[{now}] early release after the identity read failed "
                  f"({type(e).__name__}: {e}); the lockout now runs to its "
                  "own bound instead.", file=sys.stderr)
            _record_poll_error(conn, now, "c7_play_lockout",
                               "EarlyReleaseFailed", f"{type(e).__name__}: {e}")

    features = None
    try:
        f = client.send_enabled_features()
        features = {k: v for k, v in vars(f).items()}
        # Table 7.14e bit 0. Cached because the fast-poll decision is taken
        # every time drain priority flips, and re-reading LP 0xA0 there
        # would cost a long poll in the one condition where poll slots are
        # the scarce resource.
        state.fast_poll_supported = bool(
            getattr(f, "max_polling_rate_40ms", False))
    except SASError as e:
        features = {"error": f"{type(e).__name__}: {e}"}
    if heartbeat:
        heartbeat()

    # THE MACHINE-LEVEL CONFIGURATION, LP 0x1F (Table 7.10). Added
    # 2026-12-02 because nothing read it: the ACCOUNTING denomination --
    # the cents-per-credit the C-7 meters are counted in -- was not
    # stored anywhere, so a money figure held against
    # c7_total_coin_in_credits had no factor to use. The per-game
    # denominations in interrogation_games are a different quantity and
    # differ per game on a multi-denom cabinet.
    #
    # ONE poll, at an interrogation only. These values change when the
    # cabinet is reconfigured, which already opens a new epoch, so this is
    # the right frequency and it adds nothing to a poll cycle. Failure is
    # logged and survived, like every other step here: a machine that
    # will not answer 0x1F must not cost us the interrogation.
    machine_info = None
    try:
        machine_info = client.send_gaming_machine_id()
    except SASError as e:
        print(f"[{now}] LP 0x1F (machine configuration) did not answer: "
              f"{type(e).__name__}: {e}. The accounting denomination and "
              f"machine max bet stay unknown for this epoch, so the "
              f"over-max bet check falls back to the per-game max bet.",
              file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"[{now}] LP 0x1F (machine configuration) failed: "
              f"{type(e).__name__}: {e}; continuing.", file=sys.stderr)

    cur = conn.execute(
        "INSERT INTO interrogations (started_at, reason, gap_seconds, epoch_id, "
        "serial_number, asset_number, sas_version, machine_changed, "
        "identity_note, enabled_features, accounting_denomination, "
        "machine_max_bet, machine_game_id, machine_paytable_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        # NOT `state.epoch_id` ALONE -- it is None until the run resolves
        # its epoch, and a first_connect interrogation always runs before
        # that. See current_epoch_id for his rule and why §43's convention
        # gave way to it.
        (now, reason, gap_seconds,
         state.epoch_id if state.epoch_id is not None
         else current_epoch_id(conn),
         identity.get("serial_number"), identity.get("asset_number"),
         identity.get("sas_version"),
         1 if (changed and changed[0] == "machine_changed") else 0,
         changed[1] if changed else None,
         json.dumps(features, sort_keys=True, default=str),
         getattr(machine_info, "denomination", None),
         getattr(machine_info, "max_bet", None),
         getattr(machine_info, "game_id", None),
         getattr(machine_info, "paytable_id", None)))
    interrogation_id = cur.lastrowid
    _safe_commit(conn, now)

    # TICKET HISTORY FIRST, GAME DESCRIPTIONS LAST. Operator, 2026-11-29:
    # "just one thing; priority is ticket out and ticket in history."
    #
    # It had been the other way round, which put the only two reads that
    # RECOVER something behind the ~96 long polls that recover nothing.
    #
    #   ticket-out records are a DESTRUCTIVE read -- LP 0x4D function 0x00
    #     is "next unread, mark as read" -- and they are the machine's only
    #     account of tickets printed while this gateway was not listening.
    #     Nothing else can produce them later.
    #   last redeemed (LP 0x71/FF) is ONE CYCLE DEEP (SS15.12). The
    #     interrogation is the last chance to see whatever is still in it,
    #     and every poll that goes first is a chance for it to be gone.
    #   game descriptions are static configuration. LP 0x53 and LP 0xB5
    #     will answer identically in an hour, tomorrow, or on the next
    #     interrogation. Losing them to a dropped link costs a re-read.
    #
    # So if an interrogation is cut short -- a cable, a crash, a power
    # cut -- the money survives and the catalogue is what is missing. That
    # is the right way round, and with the early release above it is also
    # the order that gets the recoverable data while the cabinet is still
    # dark and quiet.
    # A CABINET THAT ANSWERED NOTHING HAS NOT TOLD US IT HAS NOTHING.
    #
    # 2026-11-30, after a power cut. The gateway came back before the EGM
    # did -- the usual order, since a Pi boots faster than a cabinet --
    # and the interrogation ran against a machine answering `got 0/1
    # bytes` to every poll. It recorded:
    #
    #   ticket-out backfill: no response at indices 1-2; this machine has
    #   no readable ticket-out buffer (no printer configured).
    #   interrogation 2 (first_connect): 0 game(s), 0 ticket-out record(s)
    #
    # BOTH FALSE. That cabinet has a printer -- 32 records had been read
    # from it an hour earlier -- and 48 games. The backfill's give-up rule
    # is right for the machine it was written for (an EGT Premier with no
    # printer, 31 timeouts at every startup), and a booting cabinet
    # produces an identical silence.
    #
    # The gateway already knew: the framing probe above had just failed
    # with the same timeout. It interrogated anyway and wrote the absence
    # down as a finding.
    #
    # This is the same shape as the stuck-framing refusal in the startup
    # path, and as the lockout's link check: AN ABSENCE OF ANSWER IS NOT
    # AN ANSWER. read_identity() is the cheapest possible probe -- it has
    # already run, above -- and a cabinet that gave none of serial, asset
    # or SAS version is not a cabinet that can be interrogated.
    #
    # It costs nothing to wait: the link coming back fires
    # comms_restored, which interrogates again with the cabinet awake.
    answering = any(identity.get(f) for f in
                    ("serial_number", "asset_number", "sas_version"))
    if not answering:
        detail = ("interrogation skipped: the cabinet answered none of "
                  "serial number, asset number or SAS version, so it is not "
                  "answering long polls at all. Nothing is concluded from "
                  "its silence -- in particular NOT that it has no printer "
                  "and no games. The link coming back triggers a fresh "
                  "interrogation.")
        print(f"[{now}] {detail}")
        _record_poll_error(conn, now, "interrogation", "CabinetNotAnswering",
                           detail)
        games = tickets = 0
        redeemed = None
    else:
        tickets = backfill_ticket_out_history(client, conn)
        redeemed = _interrogate_last_redeemed(client, heartbeat)
        games = _interrogate_games(client, conn, interrogation_id, heartbeat)

    # ONE CLOCK READING FOR BOTH, and SIXTH OF THE FAMILY.
    #
    # The duration was read twice -- once for the UPDATE, once for the
    # print -- so the database and the log disagreed by whatever the
    # commit took. Same fault as the poll count, the verdict source, the
    # lockout duration, the cadence stamp and the epoch comparison: a
    # value computed at two moments is two values.
    duration = monotonic_fn() - started
    # AND utc_now(), NOT the cycle's `now`.
    #
    # `now` is stamped when interrogate() is CALLED and this line prints
    # when it FINISHES, so a 54.6s interrogation carried a timestamp from
    # 54.6s earlier. The operator pasted exactly that on 2026-11-29:
    #
    #   21:50:31.244  LOCKED OUT
    #   21:50:32.410  ALREADY VERIFIED
    #   21:50:32.413  Play GIVEN BACK after 1.2s
    #   21:50:31.434  interrogation 95: 48 game(s), ..., 54.6s
    #
    # Sorted by their own stamps the interrogation finishes BEFORE the
    # release it contains, and a reader has no way to see that the
    # release happened one second into a pass that ran for another
    # fifty-four. With the early release this is no longer cosmetic: the
    # whole point is that work continues after play comes back, and the
    # log has to be orderable to show it.
    conn.execute(
        "UPDATE interrogations SET games_found = ?, ticket_out_records = ?, "
        "last_redeemed = ?, duration_seconds = ? WHERE id = ?",
        (games, tickets,
         json.dumps(redeemed, sort_keys=True, default=str) if redeemed else None,
         duration, interrogation_id))
    finished = utc_now()
    _safe_commit(conn, finished)
    print(f"[{finished}] interrogation {interrogation_id} ({reason}): "
          f"{games} game(s), {tickets} ticket-out record(s), "
          f"{duration:.1f}s")
    return interrogation_id


def _interrogate_games(client, conn, interrogation_id: int, heartbeat) -> int:
    """Every game the machine implements, by both routes.

    LP 0x53 carries the configuration -- denomination, max bet, paytable id,
    base percentage -- and LP 0xB5 carries the human-readable game and
    paytable NAMES that 0x53 does not. Neither is a superset, so both are
    read, and a game answering only one still gets a row.

    Game numbering starts at 1. Game 0 is "the machine as a whole" in most
    polls and is not a game, so it is not enumerated here.
    """
    # LP 0x51 is the count. If the machine will not give it, LP 0x54's list
    # of ENABLED games is a floor rather than the full set -- a disabled game
    # is still implemented and still has a configuration worth recording --
    # so it is only the fallback.
    implemented = None
    try:
        implemented = client.send_meter(LongPoll.SEND_TOTAL_GAMES_IMPLEMENTED)
    except SASError:
        pass
    if not implemented:
        try:
            enabled = client.send_enabled_game_numbers()
            implemented = max(enabled) if enabled else 0
        except SASError:
            implemented = 0
    if not implemented:
        return 0

    found = 0
    for number in range(1, int(implemented) + 1):
        config = extended = None
        try:
            config = client.send_game_n_configuration(number)
        except SASError:
            pass
        if heartbeat:
            heartbeat()
        try:
            extended = client.send_extended_game_n_information(number)
        except SASError:
            pass
        if heartbeat:
            heartbeat()
        if config is None and extended is None:
            continue
        found += 1
        conn.execute(
            "INSERT INTO interrogation_games (interrogation_id, game_number, "
            "game_id, additional_id, denomination, max_bet, progressive_group, "
            "game_options, paytable_id, base_percentage, game_name, "
            "paytable_name, progressive_levels, wager_categories, epoch_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, "
            "(SELECT id FROM machine_epochs WHERE ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1)) "
            "ON CONFLICT (interrogation_id, game_number) DO NOTHING",
            (interrogation_id, number,
             getattr(config, "game_id", None),
             getattr(config, "additional_id", None),
             getattr(config, "denomination", None),
             getattr(config, "max_bet", None) if config else getattr(extended, "max_bet", None),
             getattr(config, "progressive_group", None) if config
             else getattr(extended, "progressive_group", None),
             getattr(config, "game_options", None),
             getattr(config, "paytable_id", None),
             getattr(config, "base_percentage", None),
             getattr(extended, "game_name", None),
             getattr(extended, "paytable_name", None),
             getattr(extended, "progressive_levels", None),
             getattr(extended, "wager_categories", None)))
        # COMMIT PER GAME, not once at the end. An INSERT with no commit
        # leaves this connection holding the database's write lock, and the
        # next two long polls take the better part of a second -- times
        # forty-eight games. Measured on the lab gateway 2026-11-12: the
        # gateway client, a second process on this file, waited out its
        # whole 30 s busy timeout behind this loop and died with "database
        # is locked", so every ticket after that was refused for want of
        # anyone to carry the question. §6.1 makes a second writer a normal
        # part of the design; a writer that sits on the lock across a wire
        # exchange makes it a matter of luck.
        _safe_commit(conn, utc_now())
    return found


def _interrogate_last_redeemed(client, heartbeat) -> dict | None:
    """LP 0x71/FF, the read-only status query -- the only SAS-side record of
    the last ticket this machine was asked to redeem, including a refusal.
    One cycle deep (§15.12), so an interrogation is the last chance to see
    whatever is still in it."""
    try:
        result = client.redeem_ticket_status()
    except (SASError, AttributeError):
        return None
    finally:
        if heartbeat:
            heartbeat()
    return {k: v for k, v in vars(result).items()} if result else None


# Exceptions whose deadline is shorter than a meter sweep, so a heartbeat
# must act on them where it finds them instead of queueing them for the end.
#
#   0x67  ticket inserted            §15.12 allows 30 s
#   0x57  system validation request  §15.7 allows TEN
#
# Everything else waits: handling a cashout or a config re-read mid-sweep is
# the "long polls from inside a long poll loop" the deferral was built to
# avoid, and nothing else here has a deadline a sweep can miss.
# How many general polls one heartbeat may spend draining before it gives
# the sweep its turn back.
#
# Twenty is a whole §2.2.1 queue: a heartbeat that drains twenty and still
# finds more has met a machine generating faster than the host may poll,
# which no cap fixes and §12.2's relaxation is the only lever for. Below
# that it empties the queue and the sweep resumes with nothing waiting.
HEARTBEAT_DRAIN_CAP = 20

# Codes dispatched THE MOMENT the heartbeat drains them, instead of being
# queued in `seen` and handled after the sweep. Every entry costs poll slots
# mid-sweep and can displace an event, so this set is a deliberate trade and
# stays short.
#
#   0x67  ticket inserted         -- a customer is standing there
#   0x57  system validation req   -- §15.7's ten-second window
#   0x68  ticket transfer complete -- the server's 45 s lease (below)
#   0x51  handpay pending         -- §7.8.1: until LP 0x1B is read the
#         machine re-sends 0x51 every 15 s and the queue entry stays
#         unreported. Deferring it behind a 56 s sweep means the cabinet
#         spends the sweep shouting, and every reissue is an event slot
#         spent on a message we already have. One LP 0x1B.
#   0x3D  cash out ticket printed -- feeds the WfA fast path. A cashier
#         scanning a ticket the gateway has not filed yet falls through to
#         the LP 0x4D wire walk: 31 exchanges, ~2.6 s, which blows §11's
#         1 s hard budget on its own. This is the one entry that is NOT a
#         single poll -- it drains ticket_out_history -- so it is the one
#         to reconsider first if the sweep starts losing events.
#
# 0x68 WAS MISSING, and it is the one the SERVER waits on. 0x67 produced the
# ALLOW promptly; 0x68 produces the REDEMPTION_RESULT, and it sat in `seen`
# until the sweep ended. Measured on the lab cabinet 2026-11-12 with the
# laptop serving: sweeps of 45.9 s and 56.4 s against the server's
# LEASE_DURATION_S of 45.0, and
#
#   22:01:07  ticket-in ...131189: ALLOW 0x00 Open, 716716 cents
#   22:01:52  lease_expired: had no REDEMPTION_RESULT in 45s; now
#             UNKNOWN_REDEMPTION, locked
#   22:01:59  redemption_without_lease: machine status 0x00 (redeemed)
#
# The gateway HAD the answer and was holding it. On a machine being played
# the sweep is reliably longer than the lease, so this was not a race that
# sometimes lost -- every redemption during a sweep was guaranteed to miss,
# and the server was locking tickets that had in fact redeemed cleanly.
#
# The cost is one LP 0x71/FF, and §15.12b makes it read-only.
LATENCY_CRITICAL_EXCEPTIONS = frozenset({0x67, 0x57, 0x68, 0x51, 0x3D})




def sweep_remedies(*, drain_priority: bool, was_draining: bool,
                   full_meter_sweep: bool, full_meter_interval: float,
                   validation_meters_sweep: bool,
                   validation_meters_interval: float,
                   table_c7_sweep: bool, table_c7_interval: float,
                   poll_interval: float,
                   drain_fast_poll: bool = False,
                   decline_aft_cashout: bool = False) -> str:
    """What is ALREADY shortening this sweep, and what is left to try.

    The warning this feeds used to recommend --drain-priority flatly. That
    flag has been ON BY DEFAULT since 2026-11-11, so on every modern run it
    advised turning on a thing already running -- and the operator went
    looking for it, on 2026-11-12, during a burst that lost 13 buffers.

    Advice that names a remedy already in force is worse than no advice:
    it reads as "you have not done the obvious thing yet" to someone who
    has, and it hides the remedies that ARE still available.
    """
    in_force, left = [], []

    # THE TWO THAT RAISE THE CEILING, named first because the sweep-cost
    # remedies below do not address the thing that costs a handpay.
    #
    # 2026-11-13, button burst with the machine on autoplay: 126.85
    # events/s against the 5.0/s §2.3.3 allows. The warning named only
    # "--table-c7-interval 300", which shortens a sweep. Meanwhile the
    # cabinet asked for a validation number ELEVEN times over 9.996 s --
    # §15.7's window to the millisecond -- every LP 0x57 was pre-empted,
    # and the cashout became a handpay for 8,587.67 with a restricted
    # portion of 0. The validation pool had 191 numbers available. The
    # pool was never the problem; the drain rate was.
    #
    # Shortening the sweep does not help there. Raising the drain ceiling
    # and removing a stage from the cashout ladder do.
    if drain_fast_poll:
        in_force.append("--drain-fast-poll (40ms while draining)")
    else:
        left.append("--drain-fast-poll (THE ONE THAT RAISES THE CEILING: "
                    "one poll drains one event, so 40ms polling lifts the "
                    "drain rate from 3.3/s to 25/s and cuts each pre-empted "
                    "long poll's retry budget from ~7s to ~1s. Needs Table "
                    "7.14e bit 0: check with examples/polling_capability.py)")
    if decline_aft_cashout:
        in_force.append("--decline-aft-cashout")
    else:
        left.append("--decline-aft-cashout (§8.7 stage 1 of the cashout "
                    "ladder burns ~7.6s before the 0x57 stage even starts, "
                    "measured 2026-10-28: 0x6A x8 over 7.652s, then 0x57 x10 "
                    "over 9.796s, then handpay at 17.884s. Declining moves "
                    "money nowhere and hands those seconds to the ticket)")

    (in_force if drain_priority else left).append(
        "--drain-priority" + (" (engaged this cycle)" if was_draining
                              else " (armed, not engaged this cycle)")
        if drain_priority else "--drain-priority (defers the optional polls "
        "automatically under load; the grouped money meters and the ticket "
        "validation pool are not deferred)")

    if not full_meter_sweep:
        in_force.append("--skip-full-meter-sweep")
    elif full_meter_interval > 0:
        in_force.append(f"--full-meter-interval {full_meter_interval:g}")
    else:
        left.append("--full-meter-interval 1800 (39 polls for 39 meters, "
                    "nearly all of which Table C-7 already fetches in 13) "
                    "or --skip-full-meter-sweep")

    if not validation_meters_sweep:
        in_force.append("--skip-validation-meters-sweep")
    elif validation_meters_interval > 0:
        in_force.append(
            f"--validation-meters-interval {validation_meters_interval:g}")
    else:
        left.append("--validation-meters-interval 1800 or "
                    "--skip-validation-meters-sweep")

    if not table_c7_sweep:
        in_force.append("--skip-table-c7-sweep")
    elif table_c7_interval > 0:
        in_force.append(f"--table-c7-interval {table_c7_interval:g}")
    else:
        left.append("--table-c7-interval 300")

    # THE BIGGEST LEVER, and the one nobody reaches for, because it is not
    # about the sweep at all. §2.3.3's floor is 200 ms; anything slower
    # leaves legal collection capacity unused, and no amount of sweep
    # shortening recovers it.
    if poll_interval and poll_interval > SAS_MIN_POLL_INTERVAL_S:
        now_rate = 1.0 / poll_interval
        best = 1.0 / SAS_MIN_POLL_INTERVAL_S
        left.insert(0, (
            f"--min-poll-interval {SAS_MIN_POLL_INTERVAL_S} (you are at "
            f"{poll_interval:g}s = {now_rate:.1f} events/s; §2.3.3's floor "
            f"allows {best:.1f}/s, so {(best / now_rate - 1) * 100:.0f}% more "
            "collection is being left on the table)"))

    parts = []
    if in_force:
        parts.append("ALREADY IN FORCE: " + ", ".join(in_force) + ".")
    parts.append(("STILL AVAILABLE: " + ", ".join(left) + "."
                  ) if left else
                 "Nothing is left to shorten: every lever is already "
                 "applied, and the cabinet is simply out-producing what "
                 "§2.3.3 lets any host collect.")
    return " ".join(parts)



# The same meter, reachable by two independent long polls: a dedicated
# single-meter poll and a Table C-7 code. Derived once, here, rather than
# matched by name at run time -- a pairing that guesses is a pairing that
# will one day compare two different meters and call them a disagreement.
SINGLE_VS_C7_PAIRS: tuple[tuple[str, str], ...] = (
    ("sm_total_cancelled_credits", "c7_total_cancelled_credits"),
    ("sm_total_coin_in", "c7_total_coin_in_credits"),
    ("sm_total_coin_out", "c7_total_coin_out_credits"),
    ("sm_total_drop", "c7_total_drop_credits"),
    ("sm_total_jackpot", "c7_total_jackpot_credits"),
    ("sm_games_played", "c7_games_played"),
    ("sm_games_won", "c7_games_won"),
    ("sm_games_lost", "c7_games_lost"),
    ("sm_current_credits", "c7_current_credits"),
)


def comparable_readings(c7_column: str, sm_column: str, c7_value, sm_value,
                        sizes: dict | None = None):
    """The same meter read two ways, cut to a width both answers share.

    Returns `(c7, single)` ready to compare, or **None meaning HOLD THIS
    PAIR** -- neither agreed nor disagreed, because the cabinet has not
    said how wide it keeps the meter and the difference is exactly what an
    undeclared wider meter would produce.

    `sizes` is the declaration from the sweep being judged, `{meter code:
    BCD bytes}`, straight off LP 0x6F. It is the cabinet's own word, taken
    on the same sweep as the readings, so there is no window in which a
    pair is compared before the width that explains it has arrived.

    THREE CASES, AND THE THIRD IS THE ONE THAT WAS MISSING:

    * **The cabinet declared a width.** Both sides are cut to the narrower
      of the two and compared. A declaration that the C-7 answer itself
      OVERFLOWS is not used -- a meter reading larger than the width its
      own cabinet claims for it is a decoding fault, and cutting it down
      would hide exactly the fault this comparison exists to catch.
    * **Nothing declared, and the two differ by something other than a
      whole number of turns.** Compared as they are. A real disagreement
      is still a real disagreement.
    * **Nothing declared, and they differ by a whole number of turns of
      the narrow meter.** HELD. The gateway does not know whether it is
      looking at a wider meter that has turned over or at a cabinet
      answering wrongly, and it will not decide by assuming. The caller
      says so in the log rather than recording either verdict.
    """
    if c7_value is None or sm_value is None:
        return None
    try:
        c7 = int(c7_value)
        single = int(sm_value)
    except (TypeError, ValueError):
        return None

    sm_digits = SINGLE_METER_DIGITS.get(sm_column)
    if sm_digits is None:
        return c7, single

    declared = None
    code = C7_CODE_BY_COLUMN.get(c7_column)
    if sizes and code is not None:
        try:
            size = int(sizes.get(code) or 0)
        except (TypeError, ValueError):
            size = 0
        if size > 0:
            declared = 2 * size

    if declared is not None:
        if c7 >= 10 ** declared:
            # Wider than the cabinet says it keeps: a fault, not a width.
            return c7, single
        span = 10 ** min(declared, sm_digits)
        return c7 % span, single % span

    span = 10 ** sm_digits
    if c7 != single and (c7 - single) % span == 0:
        return None
    return c7, single


def crosscheck_single_against_c7(values: dict, previous: dict | None,
                                 sizes: dict | None = None
                                 ) -> list[tuple[str, int, int, int]]:
    """Where both paths read the same meter, do they agree?

    Operator, 2026-11-13: "C7 must become our main while meter sweep is
    there to verify/crosscheck/fallback." The first two of those are now
    the defaults and the third is the interlock; this is the middle one,
    which nothing was doing.

    THE TOLERANCE IS MEASURED, NOT CHOSEN. The two polls happen at
    different moments inside one sweep, so on a machine being played a
    cumulative meter legitimately advances between them -- comparing for
    equality would cry wolf on every cycle of a busy cabinet. But the
    most it can advance WITHIN a sweep is bounded by how far it moved
    across the whole cycle, which the previous row gives for free. So a
    difference larger than this cycle's own movement is one the two
    reads cannot both be right about.

    That makes the check silent on a quiet machine (nothing moved,
    nothing may differ) and silent on a busy one (plenty moved, a little
    skew is allowed), while still catching the thing worth catching: a
    decoding error, a wrong meter code, or a cabinet that answers
    differently through its two paths. Those do not scale with play.

    Returns (single_column, single_value, c7_value, allowed) per
    disagreement, empty when they agree or when there is nothing to
    compare.
    """
    if not previous:
        return []
    found = []
    for single, c7 in SINGLE_VS_C7_PAIRS:
        a, b = values.get(single), values.get(c7)
        if a is None or b is None:
            continue
        was = previous.get(single)
        if was is None or not isinstance(was, (int, float)):
            continue

        # A WRAP MUST NOT BE READ AS MOVEMENT, and this check used to do
        # exactly that. Found 2026-12-03, from the other agent's rollover
        # question (HANDOVER §46 Q2), and it failed in BOTH directions:
        #
        #   different widths -> A FALSE DISAGREEMENT. The fixed-width poll
        #     wraps at its own modulus while C-7's self-declared one may
        #     not, so abs(a - b) jumps to about 10**8 against a tiny
        #     `moved` and two truthful readings are reported as disagreeing.
        #
        #   the same width -> A BLIND TOLERANCE, which is the worse one
        #     because it is silent. `moved` becomes about 10**8 itself, so
        #     the allowance swells to the meter's whole range and EVERY
        #     real disagreement on that meter passes unnoticed for that
        #     cycle. A decoding error on the cycle of a wrap would have
        #     been waved straight through.
        #
        # ABSTAINING NEEDS NO WIDTH, which is why it is done here and not
        # waited on. A cumulative meter never goes down, so `a < was` is a
        # wrap, a RAM clear or a cabinet swap -- and in all three the
        # previous reading is no basis for an allowance. The decrease
        # detector and `looks_cleared` own those events; this check's job
        # is only to not invent an answer about them. It is the operator's
        # own ruling applied one function down: *"blind to the correction,
        # aware of the rollover"*.
        if a < was:
            continue

        moved = abs(a - was)

        # AND ABSTAINING ON THE CYCLE OF THE WRAP WAS ONLY HALF OF IT.
        # Found 2026-12-04, from a floor rollover frequency the operator
        # supplied. The check above clears the cycle a meter turns over on;
        # from the NEXT cycle the fixed-width poll reads the remainder
        # while a wider C-7 reads the whole figure, `moved` is back to
        # ordinary size, and this reported a disagreement every cycle for
        # the rest of the cabinet's life. The comment above named that
        # mechanism and the fix only covered the transient half of it.
        pair = comparable_readings(c7, single, b, a, sizes)
        if pair is None:
            continue
        c7_reading, single_reading = pair
        if abs(single_reading - c7_reading) > moved:
            found.append((single, single_reading, c7_reading, moved))
    return found


def c7_codes_answered(values: dict, from_fallback: set | None = None,
                      c7_said: dict | None = None) -> int:
    """How many Table C-7 columns LP 0x6F itself filled.

    Not how many were asked for. §7.21b lets a machine answer the poll and
    report an individual meter as unsupported (size 0), which arrives here
    as None -- a known absence, correctly NULL. The lab cabinet answers 125
    of 162 that way and is perfectly healthy. ZERO answered is the different
    thing: the cabinet is not doing Table C-7 at all.

    AND NOT WHAT THE FALLBACK FILLED. The LP 0x2F money fallback writes 60
    of these same columns, so counting them here would let a cabinet that
    ignores 0x6F look like it answered sixty meters -- and support
    detection would never rule it out, which is the one job it has. A
    column the fallback wrote counts only if C-7 answered it too, which is
    exactly what `c7_said` records.
    """
    from_fallback = from_fallback or set()
    c7_said = c7_said or {}
    return sum(1 for column in TABLE_C7_EXTENDED_COLUMNS
               if values.get(column) is not None
               and (column not in from_fallback or column in c7_said))


def machine_moved_this_cycle(state: "PollState", values: dict) -> bool:
    """Did anything the verification compares move since the previous cycle?

    NOT "did play happen" -- that question is too narrow, and asking it
    is what the first version got wrong. Every column in
    C7_MOVEMENT_WATCH is one the verification reads twice, seconds apart
    inside one 10-13s sweep: once in a C-7 chunk and once in the poll it
    is checked against. Anything that moves in that gap is measuring the
    gap, not the cabinet's honesty, and three such cycles distrust a
    healthy C-7. Money moves without a game being played -- a bill, a
    ticket, an AFT, a hand pay -- so the list is derived from the
    comparison rather than guessed at. See C7_MOVEMENT_WATCH.

    Unknown counts as moved: on the first cycle after a restart there is
    nothing to compare against, and a verdict reached on a cabinet that
    might have been in play is worth less than waiting one cycle.
    """
    if not state.last_meters:
        return True
    for column in C7_MOVEMENT_WATCH:
        was, now_ = state.last_meters.get(column), values.get(column)
        if was is not None and now_ is not None and was != now_:
            return True
    return False


def verify_c7_against_full_meters(state: "PollState", values: dict,
                                  now: str,
                                  conn: sqlite3.Connection | None = None,
                                  *, c7_said: dict | None = None,
                                  sizes: dict | None = None,
                                  quiet: bool = True) -> None:
    """Does this cabinet's Table C-7 agree with its own single-meter polls?

    decide_c7_support() asks whether C-7 ANSWERS. This asks whether it
    answers CORRECTLY, which is a different question and the one that
    matters for money: a cabinet whose C-7 decodes shifted answers every
    poll and passes support detection.

    Until a verdict is reached, C-7's money columns are not trusted and
    the LP 0x2F fallback supplies them -- the operator's "only after
    verifying that C7 table is matching the full meters, then we can use
    C7."

    AND THE VERDICT IS NOT THE END OF IT. The verdict is reached on the
    validation meters and the sixty, both of which are readable within
    ~90 seconds of connection. The eight single-meter pairs are not: the
    full sweep runs every 593s, so in practice they are never comparable
    on the cycle that decides, and `drop`, `jackpot`, `cancelled
    credits`, `games won` and `games lost` are reachable through NOTHING
    ELSE. The "no single-meter pair was comparable" note was written for
    an edge case and then fired on two verdicts out of two.

    So they stay OUTSTANDING past the verdict, and this keeps running
    until each has been compared and agreed. C-7 is in use the whole
    time -- the operator's "relax the wait, not the standard" applied
    once more -- and a disagreement that persists REVOKES the verdict.
    It rides the 593s sweep that already happens, so it costs nothing in
    polls.

    The one measurement that makes this necessary rather than tidy: on
    2026-11-28 23:39 the drop pair was compared for the first and only
    time and DISAGREED, c7_total_drop_credits 35,791,667 against
    sm_total_drop 35,698,841. The bug that cleared it is fixed; the
    question it raised was never asked again, because nothing asked it.
    """
    if state.c7_verified is False:
        return
    confirming = state.c7_verified is True
    if confirming and not state.c7_pairs_outstanding:
        return
    if not quiet:
        # A MOVING COUNTER IS NOT A DISAGREEMENT. Comparing two reads
        # taken seconds apart while the machine is being played measures
        # the gap between them, not the cabinet's honesty -- and three
        # such cycles would condemn a healthy C-7. A floor machine is
        # idle between players and overnight; the verdict waits for one
        # of those.
        return
    agree = disagree = 0
    mismatches = []

    compared: set = set()
    disagreed: set = set()
    nonzero: set = set()

    def compare(label: str, a, b) -> None:
        nonlocal agree, disagree
        if a is None or b is None:
            return
        compared.add(label)
        if int(a) != int(b):
            disagree += 1
            disagreed.add(label)
            mismatches.append(f"{label}: {a} vs {b}")
        elif int(a) != 0:
            agree += 1
            nonzero.add(label)

    held = []
    for c7_column, sm_column in C7_VERIFY_PAIRS:
        label = f"{c7_column}/{sm_column}"
        # THE TWO PATHS MAY NOT BE THE SAME WIDTH. Raw equality here
        # revoked the verdict on a healthy cabinet whose C-7 keeps a meter
        # wider than the fixed-width poll: three comparable sweeps of a
        # standing difference and C-7 stopped being the money source, for
        # good, on a machine that had merely been played for a year.
        pair = comparable_readings(c7_column, sm_column,
                                   values.get(c7_column),
                                   values.get(sm_column), sizes)
        if pair is None:
            if values.get(c7_column) is not None \
                    and values.get(sm_column) is not None:
                held.append(label)
            continue
        compare(label, pair[0], pair[1])

    # ACKNOWLEDGED, NOT ACTED ON. The operator's "Gateway will be
    # acknowledged that there's a rollover but no calculation will be
    # reflected to the gateway": a held pair is neither agreed nor
    # disagreed, and it is not silent either.
    if held:
        print(f"[{now}] Table C-7 pair(s) HELD, not judged: "
              f"{', '.join(held)}. The two answers differ by a whole "
              "number of turns of the fixed-width poll, which is what a "
              "wider C-7 meter past its rollover looks like -- and this "
              "cabinet has not declared a size for it (LP 0x6F, §7.21b). "
              "A width that was not declared will not be assumed here.")

    swept_pairs = sum(
        1 for c7_column, sm_column in C7_VERIFY_PAIRS
        if f"{c7_column}/{sm_column}" in compared)

    if confirming:
        # THE CONFIRMATION PASS. C-7 is already in use; this is collecting
        # the debt the verdict left. Only the eight pairs are examined --
        # the validation meters and the sixty agreed to reach the verdict
        # and re-litigating them here would only add ways to lose a sound
        # cabinet.
        # A PROVISIONAL PAIR CLEARS ONLY ON A NON-ZERO AGREEMENT. Without
        # this the confirmation pass clears all eight on the first sweep
        # -- zero equals zero -- and a cabinet promotes itself to a full
        # verdict having proved nothing at all.
        settled = {p for p in compared if p not in disagreed}
        if state.c7_provisional:
            settled &= nonzero
        still_owed = tuple(sorted(set(state.c7_pairs_outstanding) - settled))

        if disagree:
            state.c7_disagreements += 1
            if state.c7_disagreements < C7_VERIFY_DISAGREEMENTS_BEFORE_DISTRUST:
                print(f"[{now}] Table C-7 disagreed with the single-meter "
                      f"sweep AFTER being verified, on {disagree} meter(s) "
                      f"({state.c7_disagreements} of "
                      f"{C7_VERIFY_DISAGREEMENTS_BEFORE_DISTRUST} before the "
                      f"verdict is revoked): {'; '.join(mismatches)}")
                # A pair that disagreed is still owed, not settled.
                state.c7_pairs_outstanding = tuple(
                    sorted(set(still_owed) | disagreed))
                return
            # REVOKED. C-7 was trusted for money and has now been shown
            # wrong on a meter nothing else can reach, so it stops being
            # the source: c7_verified False turns the LP 0x2F fallback
            # back on for the sixty and reverts both sweep cadences to
            # every cycle.
            state.c7_verified = False
            state.c7_pairs_outstanding = ()
            # AND FORGET THE STORED ONE. A cabinet whose verdict was
            # revoked must not have the next connection restore it.
            forget_c7_verdict(conn, getattr(state, "identity", None), now)
            detail = ("Table C-7 VERDICT REVOKED. It was verified against "
                      "the validation meters, then disagreed with this "
                      f"cabinet's own single-meter polls on "
                      f"{state.c7_disagreements} consecutive comparable "
                      f"sweeps, latest {disagree} of "
                      f"{len(C7_VERIFY_PAIRS)}: {'; '.join(mismatches)}. No "
                      "longer using C-7 for money on this machine. These "
                      "five meters -- drop, jackpot, cancelled credits, "
                      "games won and games lost -- are reachable ONLY "
                      "through the single-meter sweep, which is why the "
                      "pairs were kept outstanding past the verdict.")
            print(f"[{now}] {detail}", file=sys.stderr)
            if conn is not None:
                try:
                    conn.execute(
                        "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                        "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                        (now, "table_c7", "C7VerdictRevoked", detail,
                         current_epoch_id(conn)))
                    _safe_commit(conn, now)
                except sqlite3.Error:
                    pass
            return

        state.c7_disagreements = 0
        state.c7_pairs_outstanding = still_owed
        if not still_owed:
            was_provisional = state.c7_provisional
            state.c7_provisional = False
            state.c7_provisional_baseline = None
            if was_provisional:
                print(f"[{now}] Table C-7 is NO LONGER PROVISIONAL on this "
                      "cabinet: every single-meter pair has now agreed on "
                      "real numbers rather than on zeros.")
            remember_c7_verdict(
                conn, state, now,
                f"all {len(C7_VERIFY_PAIRS)} single-meter pairs confirmed "
                "after the verdict")
            print(f"[{now}] Table C-7 single-meter pairs CONFIRMED too: all "
                  f"{len(C7_VERIFY_PAIRS)} agree, so drop, jackpot, "
                  "cancelled credits and games won/lost are now covered as "
                  "well. Nothing further outstanding on this cabinet.")
        elif settled:
            print(f"[{now}] Table C-7 single-meter pairs: "
                  f"{len(settled)} agreed, {len(still_owed)} still waiting "
                  f"for a quiet full sweep ({', '.join(still_owed)}).")
        return

    # THE VALIDATION METERS, which the operator calls the most important
    # and which §18b found were not being checked at all: the 00:10:40
    # verdict on asset 246 was reached from the sixty money meters while
    # every ticket and handpay meter went unexamined.
    #
    # Operator, 2026-11-29: "they all have to match the c7 table." So any
    # one of the sixteen disagreeing is a disagreement, and a verdict
    # waits until at least one of them has been compared -- see
    # `validation_seen` below. The LP 0x50 sweep runs every 293s, so that
    # is about one cycle in twenty-four, and it must also be a quiet one.
    validation_seen = 0
    silent_with_money = []
    for lp50_column, c7_column in C7_VALIDATION_PAIRS:
        lp50_value, c7_value = values.get(lp50_column), values.get(c7_column)
        # C-7 ANSWERING NULL ON MONEY THAT EXISTS IS THE LOUDEST CASE.
        # §7.21b lets a cabinet report a meter unsupported, size 0, which
        # becomes NULL here. That is tolerable on a meter reading zero and
        # is NOT tolerable on one where LP 0x50 is reporting tickets or
        # handpays: it means C-7 is silently short of validated money, and
        # taking it as the primary source would lose that money from every
        # report built on it.
        if c7_value is None and lp50_value:
            silent_with_money.append(f"{c7_column} is NULL while "
                                     f"{lp50_column} reports {lp50_value}")
            continue
        if lp50_value is not None and c7_value is not None:
            validation_seen += 1
        compare(f"{c7_column}/{lp50_column}", c7_value, lp50_value)

    # REPORTED, NEVER BLOCKING: four pairings taken from the spec's names
    # rather than from this cabinet's numbers. See
    # C7_VALIDATION_PAIRS_OBSERVED.
    observed_mismatch = []
    for lp50_column, c7_column in C7_VALIDATION_PAIRS_OBSERVED:
        a, b = values.get(c7_column), values.get(lp50_column)
        if a is not None and b is not None and int(a) != int(b):
            observed_mismatch.append(f"{c7_column} {a} vs {lp50_column} {b}")
    if observed_mismatch and not state.c7_observed_reported:
        state.c7_observed_reported = True
        print(f"[{now}] Table C-7 vs validation meters, UNPROVEN PAIRINGS "
              f"(not blocking, see C7_VALIDATION_PAIRS_OBSERVED): "
              f"{'; '.join(observed_mismatch)}")

    if silent_with_money:
        state.c7_verified = False
        forget_c7_verdict(conn, getattr(state, "identity", None), now)
        detail = ("Table C-7 IS SILENT ON VALIDATED MONEY THIS CABINET "
                  f"REPORTS: {'; '.join(silent_with_money)}. Not using C-7 "
                  "for money on this machine. A meter C-7 calls unsupported "
                  "(SS7.21b, size 0) is tolerable at zero and is not "
                  "tolerable where LP 0x50 is reporting tickets or "
                  "handpays.")
        print(f"[{now}] {detail}", file=sys.stderr)
        if conn is not None:
            try:
                conn.execute(
                    "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                    "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                    (now, "table_c7", "C7SilentOnValidatedMoney", detail,
                     current_epoch_id(conn)))
                _safe_commit(conn, now)
            except sqlite3.Error:
                pass
        return

    # THE 60, AGAINST EACH OTHER. Only possible while the provisional
    # period has both polls running, and it is the only check these ever
    # get: no single-meter long poll can reach them. The operator's
    # post-RAM-clear routine -- bill in, ticket out, ticket in -- moves
    # three of them, which is what turns the all-zero stalemate into a
    # verdict.
    for column, c7_value in (c7_said or {}).items():
        compare(f"{column} (0x6F vs 0x2F)", c7_value, values.get(column))

    # A PAIR IS CLEARED ONLY BY AGREEING, NEVER BY BEING SKIPPED.
    #
    # The single-meter sweep runs every 593s on the floor unit, so the
    # eight sm_* pairs are comparable on about one cycle in fifty. The
    # first version reset the streak whenever a cycle happened to see no
    # disagreement -- including the forty-nine cycles that could not see
    # one. A pair that disagrees only when the full sweep runs would
    # therefore reset every time and never reach three.
    #
    # Worse, it let the VERDICT through: on 2026-11-28 the floor gateway
    # reported c7_total_drop_credits 35,791,667 against sm_total_drop
    # 35,698,841, and VERIFIED C-7 on the next cycle, which had not read
    # either of them.
    outstanding = set(state.c7_disagreeing)
    still_open = (outstanding - {p for p in compared if p not in disagreed}
                  ) | disagreed
    state.c7_disagreeing = tuple(sorted(still_open))

    if disagree:
        state.c7_disagreements += 1
        if state.c7_disagreements < C7_VERIFY_DISAGREEMENTS_BEFORE_DISTRUST:
            # One sweep is not a measurement: see the constant.
            print(f"[{now}] Table C-7 disagreed with the single-meter sweep "
                  f"on {disagree} meter(s) "
                  f"({state.c7_disagreements} of "
                  f"{C7_VERIFY_DISAGREEMENTS_BEFORE_DISTRUST} before C-7 is "
                  f"distrusted on this machine): {'; '.join(mismatches)}")
            return
        state.c7_verified = False
        forget_c7_verdict(conn, getattr(state, "identity", None), now)
        detail = ("Table C-7 DISAGREES with this cabinet's own single-meter "
                  f"polls on {state.c7_disagreements} consecutive sweeps, "
                  f"latest {disagree} of {len(C7_VERIFY_PAIRS)} comparable "
                  f"meters: {'; '.join(mismatches)}. Not using C-7 for money "
                  "on this machine; the LP 0x2F fallback reads those meters "
                  "instead. This is a DECODE fault, not an absent table -- "
                  "C-7 answered.")
        print(f"[{now}] {detail}", file=sys.stderr)
        if conn is not None:
            try:
                conn.execute(
                    "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                    "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                    (now, "table_c7", "C7Disagrees", detail,
                     current_epoch_id(conn)))
                _safe_commit(conn, now)
            except sqlite3.Error:
                pass
        return

    if still_open:
        # Nothing disagreed THIS cycle, but something still has not been
        # shown to agree. Operator, 2026-11-28: "i prefer false refusal
        # than falsely accepting."
        return
    state.c7_disagreements = 0
    # BOTH SECTIONS, NOT ONE. Operator, 2026-11-29: "when we're doing c7
    # cross check, I would like both section A and section B to be
    # verified. then we'll be sure that we won't need to fallback to
    # other meter sweeps."
    #
    # Section A is the validation meters, readable every 293s and boosted
    # to every cycle while the question is open. Section B is the eight
    # single-meter pairs -- drop, jackpot, cancelled credits, games
    # won/lost -- reachable through NOTHING ELSE, and the only reason a
    # verdict could ever be reached without them is that the full sweep
    # runs every 593s.
    #
    # At least ONE pair, not all eight: §7.21b lets a cabinet report a
    # meter unsupported, and a rule demanding all eight would hang for
    # ever on the first cabinet that does. The pairs that were not
    # comparable stay OUTSTANDING and are collected later, revocably,
    # which is the machinery that already exists for exactly this.
    if not swept_pairs:
        return
    if not validation_seen:
        # Operator: "most important are validation meters.. they all have
        # to match the c7 table." A verdict reached without one of them
        # compared is the §18b hole: drop, jackpot, tickets and handpays
        # all unexamined while sixty other meters agreed.
        return
    if agree < C7_VERIFY_MIN_NONZERO and compared and not state.c7_provisional:
        # A WALL OF ZEROS: every comparable meter agrees, none of them on
        # a non-zero value. Not proof C-7 is right; proof that nothing
        # says it is wrong. See C7_PROVISIONAL_WATCH for why a freshly
        # cleared cabinet would otherwise never reach a verdict at all.
        state.c7_verified = True
        state.c7_provisional = True
        state.c7_provisional_baseline = {
            c: values.get(c) for c in C7_PROVISIONAL_WATCH}
        state.c7_pairs_outstanding = tuple(sorted(
            f"{c7_column}/{sm_column}"
            for c7_column, sm_column in C7_VERIFY_PAIRS))
        print(f"[{now}] Table C-7 PROVISIONALLY accepted on this cabinet: "
              f"{len(compared)} meter(s) compared and none disagreed, but "
              "every one reads ZERO -- which shows no decode fault and "
              "proves nothing else. Using C-7 so the floor can open; NOT "
              f"remembered, and all {len(C7_VERIFY_PAIRS)} single-meter "
              "pairs stay outstanding. They settle on the first quiet "
              "cycle after games played, coin in, coin out, games won and "
              "games lost have moved -- the first cashout after real play.")
        return

    if agree >= C7_VERIFY_MIN_NONZERO:
        state.c7_verified = True
        state.c7_provisional = False
        # REMEMBERED ONLY WHEN NOTHING IS OUTSTANDING. A verdict with
        # pairs still owed is not the finished article, and storing it
        # would let the next connection skip the pairs for ever -- drop
        # and jackpot never checked on a cabinet that reconnects often.
        # The confirmation pass stores it when the last pair clears.
        # WHAT THE VERDICT DID NOT COVER, WRITTEN DOWN RATHER THAN NOTED.
        # A pair already compared and agreed on this cycle is settled; the
        # rest are owed, and the confirmation pass above collects them.
        state.c7_pairs_outstanding = tuple(sorted(
            f"{c7_column}/{sm_column}"
            for c7_column, sm_column in C7_VERIFY_PAIRS
            if f"{c7_column}/{sm_column}" not in compared))
        if not state.c7_pairs_outstanding and not state.c7_provisional:
            remember_c7_verdict(
                conn, state, now,
                f"{agree} non-zero meter(s) agreed; all "
                f"{len(C7_VERIFY_PAIRS)} single-meter pairs compared")
        # NAME THE SOURCE, because the two are not interchangeable and the
        # old wording claimed the one it had not used. On 2026-11-29 the
        # verdict came entirely from the sixty money meters -- 0x6F against
        # 0x2F -- on a cycle where every sm_* was None, because the full
        # sweep runs every 593s and had last run while the cabinet was
        # being played. The line said "against the full meter sweep"
        # anyway. A log line that misnames its own evidence is the same
        # fault as one that miscounts its own polls, and it hides exactly
        # the gap worth knowing: drop, jackpot, cancelled credits and
        # games won/lost are reachable ONLY through the single-meter
        # sweep, so a cabinet can be verified with those five never
        # checked at all.
        swept = sum(1 for c7_column, sm_column in C7_VERIFY_PAIRS
                    if f"{c7_column}/{sm_column}" in compared)
        against = []
        if swept:
            against.append(f"{swept} single-meter pair(s)")
        if validation_seen:
            against.append(f"{validation_seen} validation meter(s) "
                           "via LP 0x50")
        other = len(compared) - swept - validation_seen
        if other > 0:
            against.append(f"{other} money meter(s) via LP 0x2F")
        print(f"[{now}] Table C-7 VERIFIED against "
              f"{' and '.join(against) or 'nothing'}: {agree} non-zero "
              "meter(s) agree to the unit. Using C-7 for this machine."
              # KEYED ON WHAT IS OWED, NOT ON WHAT WAS SWEPT. This read
              # `if swept` until 2026-11-29, which was right while a
              # verdict could be reached with zero pairs compared. It no
              # longer can -- the verdict now requires Section B -- so
              # `swept` is never zero and the note would never fire
              # again, including on a cycle that read one pair and left
              # seven owed. Caught by a test within a minute of the rule
              # changing, which is the only reason it is not in the next
              # log somebody reads.
              + ("" if not state.c7_pairs_outstanding else
                 f" {len(state.c7_pairs_outstanding)} single-meter "
                 "pair(s) remain OUTSTANDING: "
                 + ", ".join(p.split("/")[0][3:]
                             for p in state.c7_pairs_outstanding)
                 + ". They are checked on the first quiet cycle that "
                 "carries a full meter sweep, and a persistent "
                 "disagreement there revokes this verdict."))


def decide_c7_support(state: "PollState", values: dict, now: str,
                      conn: sqlite3.Connection | None = None, *,
                      probation_minutes: float = DEFAULT_C7_PROBATION_MINUTES,
                      mono_now: float = 0.0,
                      sweep_completed: bool = True,
                      from_fallback: set | None = None,
                      c7_said: dict | None = None) -> None:
    """Decide, by measurement, whether this cabinet does Table C-7.

    Operator, 2026-11-12: "this only applies to machines that are giving
    c7, if c7 doesn't answer or comes empty on a machine, fallback is the
    current state even disabling c7 in that case automatically. First time
    connection with the EGM will help the program to decide which strategy
    it will use automatically."

    Decides ONCE per run and then stops looking: a strategy that flips back
    and forth produces meter history nobody can read, with gaps whose cause
    is the gateway rather than the machine. A cabinet that is swapped gets
    a new run; a cabinet whose C-7 dies mid-run keeps sweeping and logs
    NULLs, which is honest and visible.

    Turning C-7 off also forces BOTH new intervals back to every cycle. It
    has to: without C-7 the 39 single polls are the only way left to
    reach most of those meters, so a stretched single-meter sweep on a
    C-7-less cabinet would leave the gateway reading 8 core polls and
    calling it meter coverage.
    """
    if state.c7_supported is not None or probation_minutes <= 0:
        return
    # AN ABANDONED SWEEP IS NOT A MEASUREMENT.
    #
    # The live drain probe abandons the remaining C-7 chunks mid-sweep and
    # setdefault()s every unread column to None. Fire it on the first
    # chunk and the row looks exactly like a cabinet that does not
    # implement LP 0x6F -- 0 of 154 answered. Three of those and this
    # turned C-7 off for the run, which ALSO forces both meter intervals
    # back to every cycle through the interlock.
    #
    # Seen on the lab cabinet 2026-11-13: a gateway whose own floor survey
    # recorded 125 of 162 C-7 codes answered was running 60 long polls a
    # cycle with no C-7 at all, because drain priority had fired during
    # the first sweeps and the detector believed it.
    #
    # The local `draining` flag the caller passes is the CYCLE-TOP
    # decision; the probe sets state.draining mid-sweep, after it. So a
    # sweep that started undrained and was abandoned looks undrained from
    # the top and is exactly the case that must not be counted.
    if not sweep_completed:
        return
    # THE CYCLE'S OWN CLOCK READING, passed in rather than taken here. A
    # second call to monotonic_fn() would be a different instant from the
    # one the cadence arithmetic above used, and -- as eight tests found
    # within a minute of this being written the other way -- it also
    # silently changes how many times the clock is read per cycle, which
    # several tests measure as a proxy for poll count.
    if state.c7_first_sweep_at is None:
        state.c7_first_sweep_at = mono_now
    state.c7_sweeps_done += 1
    answered = c7_codes_answered(values, from_fallback, c7_said)
    if answered:
        state.c7_sweeps_with_data += 1
        state.c7_empty_streak = 0
        state.c7_supported = True
        # "WHY DOES ALREADY VERIFIED STILL NEED CONFIRMED?" -- the
        # operator, 2026-11-29, reading this line 0.26s after a restored
        # verdict said "Not re-verifying".
        #
        # Because they answer different questions and neither covers the
        # other:
        #
        #   this line  does LP 0x6F REPLY on this link, this run?
        #   the verdict are the numbers it replies with RIGHT?
        #
        # The verdict is a property of the CABINET and is restored from
        # c7_verdicts across restarts. This is a property of THIS RUN --
        # the cable, the board, the comms option, a cabinet that answered
        # yesterday and does not today -- and cannot be restored, because
        # a stored row cannot tell this process that the sweep is working
        # now. If it is not, both intervals must revert to every cycle and
        # the 0x2F fallback must come back on, verdict or no verdict: a
        # held verdict for a source producing nothing is the worst of the
        # three states, and it is the one a suppressed probation check
        # would produce.
        #
        # It costs nothing: the sweep it measures was going to run anyway.
        # Only the WORD was wrong -- "CONFIRMED" beside "ALREADY VERIFIED"
        # reads as two verdicts on one question. Same family as the
        # "ALREADY VERIFIED 2.6s after VERIFIED" fault: the check was
        # right, the line made the gateway look like it was contradicting
        # itself.
        # SILENT ON A CABINET WE ALREADY HOLD A VERDICT FOR.
        #
        # Operator, 2026-11-29: "if the cabinet is already verified, that
        # means we won't need fallback. So we don't need to confirm c7
        # table again."
        #
        # He is right about the fallback, and the code already agreed with
        # him before this line was written: c7_fallback_due reads
        # `state.c7_verified is not True`, so a restored verdict turns the
        # sixty LP 0x2F meters off without consulting c7_supported at all.
        # Nothing here was switching the fallback on.
        #
        # So the ANNOUNCEMENT goes. decide_c7_support() runs BEFORE
        # verification in the cycle, which makes `c7_verified is True`
        # here mean exactly one thing -- the verdict was RESTORED, not
        # earned this cycle -- and that is the case where the line was
        # noise sitting a quarter-second under "Not re-verifying".
        #
        # THE MEASUREMENT STAYS, and it is the one thing that is not
        # redundant. A verdict says "when this cabinet answers 0x6F its
        # numbers are right". It does not say "this cabinet answers 0x6F
        # today". Those come apart whenever a technician changes a SAS
        # option in the machine menu or a comms board is swapped without
        # the firmware version moving -- and sas_version is the only part
        # of the identity that would otherwise catch it.
        #
        # What the dead-C-7 branch below does, and why nothing else can:
        # it is the ONLY writer of c7_supported = False, which is what
        # turns table_c7_sweep off, reverts --full-meter-interval and
        # --validation-meters-interval to every cycle, and brings the
        # LP 0x2F fallback back. Without it, a verified cabinet whose
        # 0x6F has gone dark reads eight core meters a cycle and writes
        # NULL for drop, jackpot, cancelled credits, handpays and tickets
        # for the whole run, saying nothing -- the cadences stretched on
        # the strength of a source that is no longer replying.
        #
        # It costs no polls: the sweep it measures ran anyway. Silence
        # when the answer is the expected one, loud when it is not, which
        # is the same rule the silent verdict re-stamp settled on.
        if state.c7_verified is not True:
            print(f"[{now}] Table C-7 is ANSWERING on this cabinet: "
                  f"{answered} of {len(TABLE_C7_EXTENDED_COLUMNS)} extended "
                  "meters answered on the first sweep that carried any, so "
                  "the sweep stays on and --full-meter-interval and "
                  "--validation-meters-interval stay as given. This is the "
                  "LINK check -- does 0x6F reply this run -- and not the "
                  "verdict on whether its numbers are right, which is "
                  "earned or restored separately.")
        return

    state.c7_empty_streak += 1
    elapsed_min = (mono_now - state.c7_first_sweep_at) / 60.0
    give_up = (state.c7_empty_streak >= C7_EMPTY_SWEEPS_BEFORE_GIVING_UP
               or elapsed_min >= probation_minutes)
    if not give_up:
        print(f"[{now}] Table C-7 answered nothing on sweep "
              f"{state.c7_sweeps_done} ({state.c7_empty_streak} in a row, "
              f"{elapsed_min:.1f} of {probation_minutes:.0f} probation "
              "minutes used). Still deciding.")
        return

    state.c7_supported = False
    why = (f"{state.c7_empty_streak} consecutive sweeps answered 0 of "
           f"{len(TABLE_C7_EXTENDED_COLUMNS)} extended meters over "
           f"{elapsed_min:.1f} minute(s)")
    print(f"[{now}] Table C-7 NOT SUPPORTED on this cabinet: {why}. "
          f"Disabling the C-7 sweep for the rest of this run -- {TABLE_C7_CHUNK_COUNT} "
          "chunks per sweep against a machine that ignores LP 0x6F is "
          "thirteen timeouts of dead air, and §2.2.1's queue does not "
          "survive that. FALLING BACK to the single-meter sweep and the "
          "validation sweep on EVERY cycle: those meters and C-7's share "
          "nothing, so there is no other source for them.")
    if conn is not None:
        try:
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, "table_c7", "C7Unsupported", why,
                 current_epoch_id(conn)))
            _safe_commit(conn, now)
        except sqlite3.Error:
            pass


def _make_credit_sampler(client, conn: sqlite3.Connection, every: int,
                         state=None):
    """LP 0x1A on an EMPTY queue only, so the credit gauge costs no event.

    WHY THIS EXISTS. Detector 7 in rte_reconcile.py is the operator's
    ledger -- credits before, minus wagers, plus wins, equals credits after
    -- and it is the only check on this project that can score an
    individual game END. Its resolution is set by how often the gauge is
    read. Today that is once per cycle, about 25 games, so a one-game fault
    is far below one interval's tolerance and only the signed total over
    hundreds of intervals can see it. One reading between consecutive games
    makes the per-game chain exact.

    THE CONSTRAINT IS THE OPERATOR'S, AND IT DECIDES THE DESIGN:

        "The cost is important. Button bursts shouldn't make the events
        lost. All our aim is gathering correct data without jeopardizing
        the correct polling."

    So this is NOT a timer. It fires only in the one moment when a poll
    provably cannot displace an event: immediately after a heartbeat has
    drained the queue to EMPTY (§18). A poll issued against an empty queue
    has no event to carry, so the slot it spends was not carrying one.

    Under a button burst the queue is never empty -- the heartbeat hits
    HEARTBEAT_DRAIN_CAP instead of returning on ExceptionCode.NONE -- and
    the sampler never runs. **It suppresses itself exactly when the machine
    is busiest, which is precisely when event collection must not be
    competed with**, and resumes with no intervention when the burst ends.
    The gauge is a convenience; the event stream is the product.

    ONE HONEST CAVEAT. Between the heartbeat reading empty and this poll
    going out, an event can arrive -- §12.3 then lets the machine answer
    THIS long poll with that event instead of the credit value. Nothing is
    lost: the event is collected by the normal pre-emption path and only
    the credit sample is missed. SASPreempted is therefore skipped in
    silence, not recorded as a fault.
    """
    def sample() -> None:
        sample.beats += 1
        if every <= 0 or sample.beats % every:
            return
        try:
            credits = client.send_meter(LongPoll.SEND_CURRENT_CREDITS)
        except SASPreempted:
            # An event beat us to the slot. It was collected; this reading
            # was not. Not a fault, and not worth a row.
            sample.preempted += 1
            return
        except SASError:
            sample.failed += 1
            return
        try:
            conn.execute(
                "INSERT INTO credit_samples "
                "(sampled_at, credits, heartbeats, epoch_id) "
                "VALUES (?, ?, ?, ?)",
                (utc_now(), int(credits), sample.beats,
                 None if state is None else state.epoch_id))
        except sqlite3.Error:
            # A sample is diagnostics. It must never abort a cycle.
            sample.failed += 1
            return
        # Committed here for the same reason as each interrogated game: an
        # uncommitted INSERT holds the write lock until whatever commits
        # next, which from inside a meter sweep can be many polls away.
        _safe_commit(conn, utc_now())
        sample.taken += 1

    sample.beats = 0
    sample.taken = 0
    sample.preempted = 0
    sample.failed = 0
    return sample


# WfA ON-DEMAND PULLS. The spec's three numbers, and what each one costs:
#
#   500 ms p95, 1 s hard, end to end     -- a cashier is at the window
#   repeat pulls >= 10 s apart            -- the abuse control
#   "an on-demand pull takes the NEXT poll slot and never interrupts an
#    in-flight poll -- a naive bypass here would reintroduce exactly the
#    mid-poll gap this project exists to remove"
#
# The third is the one with teeth, and it is satisfied structurally rather
# than by care: the servicer is only ever called from the heartbeat, which by
# construction runs BETWEEN exchanges. There is no code path from here into
# the middle of a frame, so "never interrupts an in-flight poll" is not a
# rule somebody has to remember.
#
# THE LATENCY BUDGET IS MET BY NOT GOING TO THE WIRE. A full LP 0x4D walk is
# 31 exchanges; at the ~83 ms per long poll this gateway actually measures
# that is 2.6 seconds, which blows the 1 s hard budget on its own. No amount
# of scheduling fixes that.
#
# What fixes it is that the gateway usually already knows. It drains LP 0x4D
# continuously into ticket_out_history and backfills the whole buffer at
# startup, so the ticket a cashier is scanning is normally a row we already
# have. That path costs ZERO poll slots and answers in under a millisecond.
# The wire walk is the fallback for the case the local record cannot cover --
# the gateway was down when the ticket printed, or its database was replaced.
#
# WHERE THIS DIFFERS FROM THE CREDIT SAMPLER, deliberately. That one fires
# only on an EMPTY queue, so a button burst suppresses it completely: the
# gauge is a convenience and the event stream is the product. A WfA pull
# cannot take that rule, because the thing waiting on it is a person at a
# cage window, not a detector's resolution. So the wire walk DOES run under
# load -- but it is capped per visit, it stops at its deadline, and every
# request records what it cost in poll slots. The trade is made visible
# rather than argued about.
WFA_POLLS_PER_VISIT = 4
WFA_PULL_RATE_CAP_S = 10.0
WFA_BUFFER_INDICES = 31
WFA_DEFAULT_DEADLINE_MS = 1000


def _lookup_ticket_out_local(conn: sqlite3.Connection, validation_number: int):
    """The fast path: has this gateway already seen the ticket print?

    Indexed by ticket_out_history's UNIQUE(validation_number, ...), whose
    leading column is the one asked for here. Most recent first, because a
    validation number should be unique but a pool that was re-seeded by hand
    is exactly the kind of thing that turns out not to be.
    """
    row = conn.execute(
        "SELECT amount_cents, validation_type, ticket_date, ticket_time, "
        "       ticket_number, captured_at "
        "  FROM ticket_out_history WHERE validation_number = ? "
        " ORDER BY id DESC LIMIT 1", (int(validation_number),)).fetchone()
    if row is None or row[0] is None:
        return None
    return {"amount_cents": row[0], "validation_type": row[1],
            "ticket_date": row[2], "ticket_time": row[3],
            "ticket_number": row[4], "captured_at": row[5]}



@dataclass(frozen=True)
class AftPushResult:
    """What a server AFT push did, and WHY, in one object.

    This used to be a bare `bool`, and the reason was written to
    lab_auto_actions and then dropped. So the host_requests row the server
    reads said `failed` with "see lab_auto_actions and poll_errors" --
    two tables on a gateway that §15 says gets no SSH.

    Operator, 2026-11-27, having watched a 0x87 vanish: "how can we solve
    this?" This is the answer's first half -- the reason now exists as a
    value instead of only as a log line.

    `outcome` is a host_requests state, deliberately the same vocabulary
    link_maintenance already uses ('done' | 'refused' | 'failed'):

      done     the cabinet took the money
      refused  the system worked and declined -- a cap, or the cabinet's
               own non-zero status. NOT an error, and the
               --allow-server-aft branch already got this right.
      failed   something broke mid-exchange and the outcome is unknown

    Truthy when done, so `if ok:` at the call site keeps its meaning.
    """
    outcome: str
    reason: str

    def __bool__(self) -> bool:
        return self.outcome == "done"


def _server_aft_credit(client, conn: sqlite3.Connection, now: str,
                       state: "PollState", *, cashable_cents: int,
                       restricted_cents: int, nonrestricted_cents: int,
                       pool_id: int, expiration: int, transfer_id: str,
                       monotonic_fn=time.monotonic, sleep_fn=time.sleep) -> bool:
    """Perform a server-requested AFT credit. §8.3.

    THE SAME CAPS AS THE LAB AUTO-CREDIT, deliberately. A server is not
    more trustworthy than a local flag for this purpose -- the caps exist
    because a bug that pushes money in a loop is the worst thing in this
    file, and a bug on the far end of a socket is no less likely than one
    here. AFT_PUSH_MAX_PER_RUN and AFT_PUSH_MAX_TOTAL_CENTS bound
    the run; the minimum interval bounds the rate.

    NO FLOOR CHECK, unlike the auto-credit. That one decides FOR ITSELF
    whether to push, so it must not push onto a machine that already has
    credits. This one was asked by a human through the server, who can see
    the floor; second-guessing it would make the command unreliable for no
    safety gain.
    """
    total = cashable_cents + restricted_cents + nonrestricted_cents
    if total <= 0:
        return AftPushResult("refused", "nothing to transfer: the request "
                             "carried no cashable, restricted or "
                             "nonrestricted amount")
    if state.aft_pushes >= AFT_PUSH_MAX_PER_RUN:
        _record_lab_action(conn, now, "aft_credit", f"server {transfer_id}",
                           f"REFUSED: this run has already made "
                           f"{state.aft_pushes} AFT pushes, the cap")
        return AftPushResult(
            "refused", f"this poller run has already made "
            f"{state.aft_pushes} AFT pushes, which is the "
            f"{AFT_PUSH_MAX_PER_RUN} cap. Restarting the poller resets it.")
    if state.aft_cents_pushed + total > AFT_PUSH_MAX_TOTAL_CENTS:
        _record_lab_action(conn, now, "aft_credit", f"server {transfer_id}",
                           f"REFUSED: would take this run past the "
                           f"{AFT_PUSH_MAX_TOTAL_CENTS / 100:,.2f} cap")
        return AftPushResult(
            "refused", f"this would take the poller run past its "
            f"{AFT_PUSH_MAX_TOTAL_CENTS / 100:,.2f} total cap "
            f"({state.aft_cents_pushed / 100:,.2f} already pushed). "
            f"Restarting the poller resets it.")
    if (state.aft_last_push_mono is not None
            and monotonic_fn() - state.aft_last_push_mono
            < AFT_PUSH_MIN_INTERVAL_S):
        _record_lab_action(conn, now, "aft_credit", f"server {transfer_id}",
                           f"REFUSED: inside the "
                           f"{AFT_PUSH_MIN_INTERVAL_S}s minimum interval")
        return AftPushResult(
            "refused", f"inside the {AFT_PUSH_MIN_INTERVAL_S:.0f}s minimum "
            f"interval between AFT pushes. Wait and send it again; "
            f"restarting the poller also resets it.")
    # LP 0x74 with lock code 0xFF: status only, no lock. Needed for the
    # asset number the transfer must carry, and it is the one read that
    # proves the cabinet is actually answering before money is sent.
    try:
        lock = client.aft_game_lock_and_status_request(lock_code=0xFF)
    except SASError as e:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "aft_game_lock_and_status_request(server push)",
             type(e).__name__, str(e),
             current_epoch_id(conn)))
        _safe_commit(conn, now)
        # Silence is not consent. Refusing to push on a failed read is the
        # difference between this and a money printer.
        return AftPushResult(
            "failed", f"the cabinet did not answer LP 0x74 (lock/status), so "
            f"nothing was sent to it: {type(e).__name__}: {e}")
    tag = f"SRV{transfer_id[:8]}" if transfer_id else f"SRV{int(time.time())}"
    try:
        result = client.aft_transfer_funds(
            transfer_code=AFT_TRANSFER_CODE_FULL_ONLY,
            transaction_index=0x00,
            transfer_type=int(AftTransferType.IN_HOUSE_TO_GAMING_MACHINE),
            cashable_amount=cashable_cents,
            restricted_amount=restricted_cents,
            nonrestricted_amount=nonrestricted_cents,
            pool_id=pool_id,
            expiration=expiration,
            asset_number=lock.asset_number,
            registration_key=bytes(20),
            transaction_id=tag,
        )
    except SASError as e:
        # An exchange that fails AFTER the machine acted looks identical to
        # one that failed before. NOT retried with a fresh transaction ID:
        # that is how a cabinet gets paid twice.
        state.aft_pushes += 1
        state.aft_last_push_mono = monotonic_fn()
        _record_lab_action(
            conn, now, "aft_credit", f"server {transfer_id} as {tag}",
            f"FAILED ({type(e).__name__}: {e}) -- it may or may not have "
            "landed. Not retried: reusing the ID risks status 0x81, a fresh "
            "one risks paying twice. Reconcile from the meters.")
        return AftPushResult(
            "failed", f"the transfer exchange broke after the machine may "
            f"have acted ({type(e).__name__}: {e}). NOT retried: reusing the "
            f"transaction ID risks status 0x81 and a fresh one risks paying "
            f"twice. Reconcile from the meters.")
    state.aft_pushes += 1
    state.aft_cents_pushed += total
    state.aft_last_push_mono = monotonic_fn()
    category, _ = describe_aft_transfer_status(result.transfer_status)
    if category == "PENDING":
        # §8.8: an unacknowledged completion makes the machine reissue
        # exception 0x69 every fifteen seconds forever, as a PRIORITY
        # exception ahead of anything queued.
        for _ in range(12):
            sleep_fn(1.0)
            try:
                final = client.aft_interrogate_transfer(0x00, acknowledge=True)
            except SASError:
                break
            category, _ = describe_aft_transfer_status(final.transfer_status)
            if category != "PENDING":
                result = final
                break
    # WHAT THE MACHINE WAS HOLDING WHEN IT ANSWERED, recorded with the
    # answer. LP 0x74 told us this a second before the transfer and the
    # first version threw it away, so a 0x8F -- "existing restricted
    # amounts from a DIFFERENT POOL" -- named the problem without naming
    # the pool, and the one number needed to fix it was already in hand.
    # Operator, 2026-11-13, on the first real server push: status 0x8F,
    # and nothing anywhere said which pool the cabinet was on.
    held = (f"machine held {lock.current_cashable_amount / 100:,.2f} "
            f"cashable, {lock.current_restricted_amount / 100:,.2f} "
            f"restricted (pool {lock.restricted_pool_id}), "
            f"{lock.current_non_restricted_amount / 100:,.2f} nonrestricted")
    hint = ""
    if (result.transfer_status == AFT_STATUS_RESTRICTED_POOL_MISMATCH
            and restricted_cents):
        hint = (f" -- §8.3: a machine holds ONE restricted pool at a time "
                f"and this one is on pool {lock.restricted_pool_id}, not "
                f"{pool_id}. Either push to pool "
                f"{lock.restricted_pool_id}, or clear the "
                f"{lock.current_restricted_amount / 100:,.2f} restricted "
                "balance first.")
    elif (result.transfer_status == AFT_STATUS_UNABLE_AT_THIS_TIME
            and restricted_cents
            and lock.restricted_pool_id != pool_id):
        # MEASURED, not inferred -- see AFT_STATUS_UNABLE_AT_THIS_TIME.
        # 0x8F had a hint from the first day and 0x87 had none, so the
        # one status this cabinet actually returns under load was the one
        # nobody was told anything about.
        hint = (f" -- §8.3: this cabinet returns 0x87 for a restricted "
                f"transfer that would commit a NEW pool while a game is in "
                f"progress. It is on pool {lock.restricted_pool_id} and this "
                f"asked for pool {pool_id}. The same push succeeds on an "
                f"idle machine, and a push to pool "
                f"{lock.restricted_pool_id} succeeds under full load. Wait "
                f"for play to pause, or push to pool "
                f"{lock.restricted_pool_id}.")
    _record_lab_action(
        conn, now, "aft_credit",
        f"server {transfer_id} as {tag}: "
        + ", ".join(f"{v / 100:,.2f} {k}" for k, v in
                    (("cashable", cashable_cents),
                     ("restricted", restricted_cents),
                     ("nonrestricted", nonrestricted_cents)) if v)
        + (f", pool {pool_id}" if pool_id else "")
        + f"; {held}",
        f"status 0x{result.transfer_status:02X} {category}{hint}")
    # "SUCCESSFUL", not "COMPLETE". Table 8.3e's own category for 0x00 is
    # SUCCESSFUL, and this compared against a word that never appears --
    # so the first AFT push that actually worked, 2026-11-13T01:29:33,
    # recorded "status 0x00 SUCCESSFUL" in lab_auto_actions and `failed`
    # in host_requests, for the same transfer. The money moved and the
    # server was told it had not.
    #
    # Compared against the decoder rather than a literal, so the next
    # person to rename a category breaks a test instead of a report.
    if category == AFT_CATEGORY_SUCCESSFUL:
        return AftPushResult("done", "")
    # THE CABINET DECLINING IS A REFUSAL, NOT A FAILURE. It answered, the
    # exchange completed, and it said no -- with a reason that now travels
    # instead of staying in lab_auto_actions.
    _, detail = describe_aft_transfer_status(result.transfer_status)
    return AftPushResult(
        "refused",
        f"the cabinet answered 0x{result.transfer_status:02X} {category}: "
        f"{detail}{hint}")


def _make_request_servicer(client, conn: sqlite3.Connection, state=None, *,
                           now_fn=utc_now, clock=time.monotonic,
                           polls_per_visit: int = WFA_POLLS_PER_VISIT,
                           rate_cap_s: float = WFA_PULL_RATE_CAP_S,
                           allow_server_aft: bool = False):
    """Serve inbound host_requests at poll-slot boundaries.

    Returns a callable taking no arguments. Call it from the heartbeat and
    nowhere else -- see the note above on why that placement IS the
    never-interrupt rule.

    One request is worked at a time. A walk that does not finish inside one
    visit keeps its position and resumes on the next, so a request never
    holds the sweep: it takes `polls_per_visit` slots, yields, and comes
    back.
    """
    walk = {}            # in-flight buffer walk, if any: id -> next index

    def _finish(req_id, started_at, *, state_name, served_from=None,
                amount=None, payload=None, error=None, polls=0):
        now = now_fn()
        latency = None
        if started_at is not None:
            latency = int(max(0.0, (clock() - started_at)) * 1000)
        conn.execute(
            "UPDATE host_requests SET state = ?, completed_at = ?, "
            "       served_from = ?, amount_cents = ?, result_json = ?, "
            "       error = ?, latency_ms = ?, "
            "       polls_spent = polls_spent + ? "
            " WHERE id = ?",
            (state_name, now, served_from, amount,
             json.dumps(payload) if payload is not None else None,
             error, latency, int(polls), req_id))
        _safe_commit(conn, now)
        walk.pop(req_id, None)

    def _elapsed_ms(requested_at: str) -> float:
        """How long the SERVER has been waiting. The budget is end to end,
        so it runs from the row's own requested_at and not from the moment
        this gateway noticed it."""
        try:
            started = datetime.datetime.fromisoformat(requested_at)
        except (TypeError, ValueError):
            return 0.0
        if started.tzinfo is None:
            started = started.replace(tzinfo=datetime.timezone.utc)
        delta = datetime.datetime.now(datetime.timezone.utc) - started
        return delta.total_seconds() * 1000.0

    def _service_aft_push(req_id: int, started) -> None:
        """A server-pushed AFT credit (§8.3), performed here because this
        process owns the serial port.

        REFUSED BY DEFAULT. The operator's standing instruction of
        2026-11-08 was "no AFT fund transfer, no machine state change,
        read only"; he asked for server AFT on 2026-11-12. Both hold: the
        capability exists and moving money needs somebody to have typed
        --allow-server-aft on this cabinet. A refusal is recorded in the
        row, not swallowed, so the server learns why nothing happened --
        which is exactly what the hand-written script it replaces could
        not do.
        """
        try:
            asked = json.loads(conn.execute(
                "SELECT request_json FROM host_requests WHERE id = ?",
                (req_id,)).fetchone()[0] or "{}")
        except (sqlite3.Error, TypeError, ValueError) as e:
            _finish(req_id, started, state_name="failed",
                    error=f"unreadable aft_push payload: {e}")
            return
        if not allow_server_aft:
            _finish(req_id, started, state_name="refused",
                    error="this poller was not started with "
                          "--allow-server-aft, so it will not move money "
                          "onto the machine. Nothing was sent to the EGM.")
            print(f"[{now_fn()}] REFUSED a server AFT push "
                  f"({asked.get('transfer_id')}): --allow-server-aft was not "
                  "given. The gateway is read-only to the EGM.")
            return
        if state is None:
            _finish(req_id, started, state_name="failed",
                    error="no poll state; cannot account for AFT caps")
            return
        spent_before = state.aft_pushes
        res = _server_aft_credit(
            client, conn, now_fn(), state,
            cashable_cents=int(asked.get("cashable") or 0),
            restricted_cents=int(asked.get("restricted") or 0),
            nonrestricted_cents=int(asked.get("nonrestricted") or 0),
            pool_id=int(asked.get("pool_id") or 0),
            expiration=int(asked.get("expiration") or 0),
            transfer_id=str(asked.get("transfer_id") or ""))
        # THE REASON GOES IN THE ROW THE SERVER READS.
        #
        # This said `state_name="done" if ok else "failed"` with
        # error="the transfer did not complete; see lab_auto_actions and
        # poll_errors". Three things wrong with that, all fixed here: a
        # refusal was filed as a failure, the specific reason was dropped,
        # and what replaced it pointed at two tables on a headless box.
        #
        # The --allow-server-aft branch above has always done this
        # correctly, so the right behaviour was already in this function.
        _finish(req_id, started,
                state_name=res.outcome,
                served_from="aft",
                amount=(int(asked.get("cashable") or 0)
                        + int(asked.get("restricted") or 0)
                        + int(asked.get("nonrestricted") or 0)),
                error=None if res else res.reason,
                polls=max(0, state.aft_pushes - spent_before))

    def service() -> None:
        try:
            row = conn.execute(
                "SELECT id, kind, validation_number, deadline_ms, "
                "       requested_at, state "
                "  FROM host_requests "
                " WHERE state IN ('pending','claimed') ORDER BY id LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            return
        if row is None:
            return
        req_id, kind, number, deadline_ms, requested_at, req_state = row
        started = clock()

        if kind == "aft_push":
            _service_aft_push(req_id, started)
            return
        if kind != "wfa_pull":
            _finish(req_id, None, state_name="failed",
                    error=f"unknown request kind {kind!r}")
            return
        if number is None:
            _finish(req_id, None, state_name="failed",
                    error="wfa_pull with no validation_number")
            return

        if req_state == "pending":
            conn.execute(
                "UPDATE host_requests SET state = 'claimed', claimed_at = ? "
                " WHERE id = ?", (now_fn(), req_id))
            _safe_commit(conn, now_fn())

        # THE FAST PATH, and the reason the budget is achievable at all.
        local = _lookup_ticket_out_local(conn, number)
        if local is not None:
            _finish(req_id, started, state_name="done", served_from="local",
                    amount=local["amount_cents"], payload=local, polls=0)
            return

        # Past the hard deadline: stop spending the event stream on somebody
        # who is no longer waiting. Expired is not failed -- the request was
        # well formed and the answer simply did not arrive in time.
        budget = deadline_ms if deadline_ms else WFA_DEFAULT_DEADLINE_MS
        if _elapsed_ms(requested_at) > budget:
            _finish(req_id, started, state_name="expired",
                    error=f"deadline {budget} ms exceeded before an answer",
                    polls=0)
            return

        # THE 10-SECOND PULL CAP, and the case it actually protects.
        #
        # The first version of this guarded a repeat of a ticket we had
        # already FOUND, which is close to dead code: a successful walk
        # inserts the record into ticket_out_history, so the next scan of
        # the same ticket is answered by the fast path above at zero cost
        # and never reaches here. A test caught it on the day it was
        # written.
        #
        # The expensive repeat is the one that finds NOTHING. A validation
        # number the cabinet's buffer does not hold costs a full 31-index
        # walk EVERY time it is scanned, and a cashier with a bad ticket
        # will scan it more than once. That is the abuse the cap is for, so
        # the lookup below deliberately does NOT require an amount: a
        # remembered "not in the buffer" is exactly what must be reused.
        cached = conn.execute(
            "SELECT amount_cents, result_json, completed_at FROM host_requests "
            " WHERE validation_number = ? AND state = 'done' AND id <> ? "
            " ORDER BY id DESC LIMIT 1", (int(number), req_id)).fetchone()
        if cached is not None and _elapsed_ms(cached[2]) < rate_cap_s * 1000:
            _finish(req_id, started, state_name="done", served_from="cache",
                    amount=cached[0],
                    payload=json.loads(cached[1]) if cached[1] else None,
                    polls=0)
            return

        # THE SLOW PATH. One index per poll slot, `polls_per_visit` of them,
        # then yield back to the sweep and resume on the next heartbeat.
        index = walk.get(req_id, 1)
        spent = 0
        while spent < polls_per_visit and index <= WFA_BUFFER_INDICES:
            try:
                record = client.send_enhanced_validation_information(
                    function_code=index)
            except SASError:
                # A machine with no printer ignores every index (§4.4), and a
                # single timeout is not evidence either way. Count the slot,
                # move on; the deadline is what ends this, not one failure.
                spent += 1
                index += 1
                continue
            spent += 1
            index += 1
            if _is_empty_ticket_out_record(record):
                continue
            _insert_ticket_out_record(conn, record, now_fn())
            if int(record.validation_number) == int(number):
                _finish(req_id, started, state_name="done",
                        served_from="buffer-walk",
                        amount=record.amount_cents,
                        payload={"amount_cents": record.amount_cents,
                                 "validation_type": record.validation_type,
                                 "ticket_date": record.date,
                                 "ticket_time": record.time,
                                 "ticket_number": record.ticket_number,
                                 "buffer_index": record.index_number},
                        polls=spent)
                return

        conn.execute(
            "UPDATE host_requests SET polls_spent = polls_spent + ? WHERE id = ?",
            (spent, req_id))
        _safe_commit(conn, now_fn())
        service.polls_spent += spent
        if state is not None:
            state.wfa_polls_spent += spent

        if index > WFA_BUFFER_INDICES:
            # The whole buffer, and the number is not in it. That is an
            # ANSWER, not a failure: §15.10's buffer holds 31 records and a
            # busy cabinet wraps it. The server's fallback is the physical
            # visit, and it needs to know it has reached that point.
            _finish(req_id, started, state_name="done",
                    served_from="buffer-walk", amount=None,
                    payload={"found": False,
                             "searched_indices": WFA_BUFFER_INDICES},
                    polls=0)
            return
        walk[req_id] = index

    service.polls_spent = 0
    return service


def _make_heartbeat(client, conn: sqlite3.Connection, now: str, seen: list,
                    *, rte: bool = False, state: "PollState | None" = None,
                    credit_sampler=None, request_servicer=None,
                    now_fn=utc_now):
    """A general poll to run between long polls, so the machine's exception
    queue is drained while the meter sweep is in progress.

    Without this the sweep is one long silence. Measured on an EGT Premier:
    73 long-poll exchanges taking 6.07s, and with the cycle's sleep a gap of
    7.12s between general polls -- against a queue about 35 deep which, at
    the 2.4 exceptions/sec a single player generates in turbo mode, fills in
    roughly 15 seconds. That is half the queue spent on every cycle, for no
    reason other than ordering, and the margin vanishes with a second event
    source or a slower disk. Exception 0x70, buffer overflow, is what the
    machine reports once it has gone.

    Codes are collected rather than acted on here, and dispatched after the
    sweep: handling a ticket or cashout mid-sweep would mean issuing long
    polls from inside a long poll loop. One sweep of latency is well within
    the 30 seconds section 15.12 allows for a validation response.

    THE INTERLEAVED BUFFER IS DRAINED FIRST, and that ordering is the whole
    reason this function touches it at all. Under RTE an event can arrive in
    place of a LONG poll's reply (12.3); the client keeps it, and the cycle
    used to write those only at the end -- after every heartbeat code. So an
    event that arrived DURING the long poll immediately before a heartbeat
    was stored AFTER the heartbeat's own event, and the row ids ran backwards
    against arrival.

    On the 41-hour soak that inverted two game starts in one cycle: ids 2883
    and 2884 carried total_coin_in 281,750 and 281,725, in that order. Since
    12.5.3's total_coin_in only ever rises, rte_reconcile read the inversion
    as a 50-credit jump with a 25-credit wager and reported 300 credits
    "unaccounted for" across twelve gaps -- in adjacent pairs, which is the
    signature of a swap rather than a loss. Nothing had been lost. Draining
    here puts both sources into one list in true arrival order.

    Entries are (code, fields, source) because the two sources keep their own
    labels: an event that pre-empted a long poll is still 'rte-interleaved',
    not something the heartbeat found.

    UNDER RTE THIS MUST USE THE RTE POLL, and getting that wrong is not a
    cosmetic bug. ``general_poll()`` returns ``response[0]``, the first byte
    of the reply. In the ordinary mode that byte IS the exception code; under
    real time event reporting the reply is Table 12.5's "address, FF, code,
    data..., CRC", so the first byte is the gaming machine's ADDRESS. On
    address 1 every heartbeat then reports a phantom "exception 0x01", and
    worse, it consumes one byte of a multi-byte frame and leaves the rest in
    the buffer for the next read to misframe.

    Found on an idle lab cabinet within a minute of the first --rte run: ten
    or eleven "exception 0x01 drained during the meter sweep: unknown/
    unassigned code 0x01" per cycle, followed by a burst of interleaved
    events whose codes were partly frame fragments. The cycle's own general
    poll had been converted; this one had not.
    """

    def note(code: int, fields: dict | None, source: str,
             at: str | None = None) -> None:
        """Queue the code, or act on it now if its deadline is short.

        THE DEFERRAL MISSES THE DEADLINE, and the lab proved it. A 0x67
        collected by a heartbeat used to wait for the whole sweep: 5.4 s on an
        ordinary cycle, 16.8 s on a Table C-7 cycle, and **69.4 s** during the
        startup interrogation measured on 2026-11-02. §15.12 gives thirty
        seconds, so the machine had returned the ticket long before we read
        LP 0x70 -- which is why four ticket_in_events rows that day say
        "exception 0x67 fired but LP 0x70 reported no ticket in escrow".

        §15.7 gives a system validation request only TEN seconds, so 0x57 is
        worse: a C-7 cycle alone overruns it, and a 0x57 that goes unanswered
        becomes a handpay.

        The objection to dispatching here was "issuing long polls from inside a
        long poll loop". SAS has no rule against that -- a sweep IS a sequence
        of long polls, and Table 3.1's implied-ACK concern is about REPEATED
        IDENTICAL polls, which these are not.
        """
        if state is not None:
            # Every code the heartbeat sees costs one poll slot, which is
            # the resource the drain probe is measuring. Counted here,
            # before the latency-critical branch, so both paths weigh the
            # same.
            state.events_seen_live += 1
        # WHEN IT WAS DRAINED, not when the cycle began.
        #
        # `now` is computed once per cycle. On a 2-second cycle that is
        # harmless; on the 56.4-second sweep measured 2026-11-12 it means
        # every event in the sweep claims the same instant, up to 56
        # seconds before it actually arrived. The screenshot that found it
        # showed forty-odd lines all stamped 22:01:05.271459.
        #
        # The row ids still carry arrival ORDER, which is why nothing has
        # mis-ordered -- but every DURATION measured from this table was
        # wrong, and unwanted_handpays.py carries a `gap == 0 and
        # _id > button_id` special case that exists only to work around
        # it. The fix belongs here, at the source.
        at = at or now_fn()
        if int(code) in LATENCY_CRITICAL_EXCEPTIONS:
            try:
                _dispatch_exception(client, conn, at, int(code),
                                    source=source, state=state, fields=fields)
            except SASError:
                # Best-effort, exactly like the heartbeat itself: the sweep
                # must not abort because a ticket could not be answered.
                pass
            return
        seen.append((int(code), fields, source, at))

    def _drain_interleaved() -> None:
        """Anything that pre-empted a long poll arrived BEFORE whatever this
        heartbeat is about to read. Draining it first is what keeps row ids
        in arrival order -- see the inversion described above."""
        if not rte:
            return
        try:
            for event in client.drain_rte_events():
                note(int(event.code), event.fields or None,
                     "rte-interleaved", getattr(event, "arrived_at", None))
        except SASError:
            pass

    def heartbeat() -> None:
        heartbeat.count += 1
        _drain_interleaved()

        # THE WfA SLOT. This is the "next poll slot" the scheduling rule
        # names: we are between exchanges, nothing is in flight, and a
        # request serviced here cannot open a mid-poll gap.
        #
        # It sits AFTER the interleaved drain and is followed by another,
        # because the servicer may issue LP 0x4D and §12.3 lets an event
        # arrive in its place. Without the second drain those events would be
        # filed after this heartbeat's own and the ids would run backwards --
        # the same inversion that once produced twelve phantom "lost" game
        # starts in adjacent pairs.
        if request_servicer is not None:
            try:
                request_servicer()
            except sqlite3.Error:
                # An inbound request must never be able to stop the sweep.
                # The row stays claimed and the next visit picks it up.
                pass
            _drain_interleaved()
        # DRAIN TO EMPTY, not once.
        #
        # A heartbeat used to take exactly one general poll and return, so a
        # sweep alternated long poll / general poll blindly. That drains ONE
        # event per two slots while events can arrive faster, so under a
        # burst the queue falls further behind with every pair.
        #
        # The queue is what decides whether anything is lost, and the
        # inequality is:
        #
        #     sweep duration  <  queue depth / event rate
        #
        # At 300 ms, 60 long polls is 18 s of sweep. Against this cabinet's
        # measured 67-deep queue and a 3.2 events/s burst the limit is 20.9 s,
        # so it survived with 14% to spare. Against §2.2.1's guaranteed 20 the
        # limit is 6.2 s, and the same sweep is THREE TIMES OVER. That is the
        # floor risk, not a bench curiosity.
        #
        # Draining to empty removes the sweep's duration from the inequality
        # altogether: the queue can only grow by what arrives between two
        # checks, however long the whole sweep takes. A 73-poll sweep becomes
        # safe on a cabinet that guarantees only 20.
        #
        # THE CAP IS NOT OPTIONAL. A machine firing events continuously would
        # otherwise hold the sweep forever, and a meter row that never gets
        # written is worse than a late one. On the cap the sweep resumes and
        # the next heartbeat carries on draining -- nothing is dropped, it
        # just takes longer.
        drained = 0
        while drained < HEARTBEAT_DRAIN_CAP:
            try:
                if rte:
                    event = client.general_poll_rte()
                    # §12.6: silence is no activity, not a failure.
                    if event is None or int(event.code) == ExceptionCode.NONE:
                        # THE QUEUE IS EMPTY. This is the only moment a
                        # credit poll cannot cost an event, so it is the
                        # only moment one is issued. See
                        # _make_credit_sampler.
                        if credit_sampler is not None:
                            credit_sampler()
                        return
                    note(int(event.code), event.fields or None,
                         "rte-heartbeat", getattr(event, "arrived_at", None))
                else:
                    code = client.general_poll()
                    if code == ExceptionCode.NONE:
                        if credit_sampler is not None:
                            credit_sampler()
                        return
                    note(int(code), None, "heartbeat")
            except SASError:
                # A failed heartbeat is not this cycle's problem to solve --
                # the cycle's own general poll has its own retry path.
                # Draining is best-effort; the sweep must not abort over it.
                return
            drained += 1
            heartbeat.count += 1
        heartbeat.capped += 1

    # How many general polls this sweep actually spent. Read by the caller
    # for the meter_poll=.../N label: the heartbeats share the §2.3.3 budget
    # with the long polls, so a label that counts only long polls understates
    # what the cycle put on the wire.
    heartbeat.count = 0
    # How many heartbeats hit the drain cap. Non-zero means events were
    # arriving faster than one heartbeat could clear, which is the signal
    # that the machine is under a burst -- worth seeing rather than
    # inferring from cycle length afterwards.
    heartbeat.capped = 0
    return heartbeat


def _general_poll_with_retry(
    client, conn: sqlite3.Connection, now: str, *, max_attempts: int,
    sleep_fn=time.sleep, rte: bool = False
) -> tuple[int, int, dict | None]:
    """SAS delivers exactly one pending exception per poll (§2.2.1); if
    the host doesn't drain it before the next one arrives, the earlier
    exception is overwritten with no trail at all — a real event, gone,
    undetectable afterwards. Per the Decisions Annex D-09, "the mirror
    of ghost redemption": a failed or garbled general poll is therefore
    re-polled immediately here, not deferred to the next --interval
    cycle, for up to ``max_attempts`` consecutive tries — capped so one
    unresponsive machine can't consume the whole cycle budget chasing a
    dead link (D-09's own reasoning is about a round-robin across many
    machines; this tool only ever talks to one, but the underlying
    exception-overwrite risk is identical).

    "Immediate" is paced, not truly zero-delay: SAS 6.02 §2.3.3 forbids
    polling a single machine faster than once per 200 ms
    (SAS_MIN_POLL_INTERVAL_S) — a retry loop with no pacing would
    violate that floor whenever an attempt fails fast (a checksum
    error, say, rather than a timeout that already ran out the clock).
    Each attempt after the first waits out whatever's left of that
    200 ms window since the previous attempt started, never more.

    Returns (exception_code, attempt_number, rte_fields) on success.
    Raises the final SASError if every attempt fails. Every failed
    attempt is logged to poll_errors individually, numbered, so a flaky
    link shows up as a distinguishable run of attempts rather than one
    opaque failure.

    Under ``rte`` the poll is LP 0x0E's Table 12.5 message rather than a
    single byte, and silence means something different: 12.6 says a
    machine in real time event mode reports no activity by sending
    NOTHING, so a None here is the idle it looks like, not a timeout to
    retry. Retrying it would spend the whole attempt budget every quiet
    cycle. (The lab cabinet sends an explicit code-00 event anyway, in
    defiance of 12.6; both shapes land on ExceptionCode.NONE here.)
    """
    last_error: SASError | None = None
    attempt_started: float | None = None
    for attempt in range(1, max_attempts + 1):
        if attempt_started is not None:
            remaining = SAS_MIN_POLL_INTERVAL_S - (time.monotonic() - attempt_started)
            if remaining > 0:
                sleep_fn(remaining)
        attempt_started = time.monotonic()
        try:
            if not rte:
                return client.general_poll(), attempt, None
            event = client.general_poll_rte()
            if event is None:
                return int(ExceptionCode.NONE), attempt, None
            return int(event.code), attempt, (event.fields or None)
        except SASError as e:
            last_error = e
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, f"general_poll(attempt {attempt}/{max_attempts})", type(e).__name__, str(e),
                 current_epoch_id(conn)),
            )
            _safe_commit(conn, now)
    assert last_error is not None  # max_attempts >= 1 is enforced by argparse/callers
    raise last_error


def poll_and_log(
    client,
    conn: sqlite3.Connection,
    state: PollState,
    history: HistoryConfig,
    *,
    anomaly: bool = False,
    now_fn=utc_now,
    monotonic_fn=time.monotonic,
    db_size_warning_mb: int = 0,
    db_size_fn=_db_file_size_bytes,
    full_meter_sweep: bool = True,
    table_c7_sweep: bool = True,
    table_c7_interval: float = DEFAULT_TABLE_C7_INTERVAL,
    validation_meters_sweep: bool = True,
    full_meter_interval: float = DEFAULT_FULL_METER_INTERVAL,
    validation_meters_interval: float = DEFAULT_VALIDATION_METERS_INTERVAL,
    disable_gaming_until_c7_verdict: bool = False,
    c7_verdict_timeout_seconds: float = C7_VERDICT_DISABLE_TIMEOUT_S,
    c7_probation_minutes: float = DEFAULT_C7_PROBATION_MINUTES,
    heartbeat_every: int = 8,
    last_accepted_bill_poll: bool = True,
    interval: float | None = None,
    general_poll_retries: int = DEFAULT_GENERAL_POLL_RETRIES,
    pool_age_alert_hours: float = DEFAULT_POOL_AGE_ALERT_HOURS,
    # 0 here, DEFAULT_POOL_DEPTH_ALERT at the CLI, for the same reason
    # drain_priority is False here and on at the CLI: the command line is
    # the product default, and a test that seeds a three-number pool is
    # not a gateway running out -- it is a fixture. Tests that mean to
    # exercise the alert pass the threshold explicitly.
    pool_depth_alert: int = 0,
    retry_sleep_fn=time.sleep,
    rte: bool = False,
    credit_poll_every: int = 0,
    serve_host_requests: bool = False,
    allow_server_aft: bool = False,
    comms_gap_seconds: float = DEFAULT_COMMS_GAP_SECONDS,
    drain_priority: bool = False,
    drain_fast_poll: bool = False,
    drain_fast_poll_interval: float = SAS_FAST_POLL_INTERVAL_S,
    burst_preemptions: int = DRAIN_BURST_PREEMPTIONS,
    drain_fast_poll_fallback: float = 0.0,
    play_params=None,
) -> None:
    """Run one full cycle: a general poll (retried immediately, up to
    ``general_poll_retries`` consecutive attempts, on failure — see
    _general_poll_with_retry()'s docstring for why — dispatching to
    ticket-in/ticket-out capture on the relevant exception codes), a
    validation_pool age check (see _check_pool_age()), then the full
    meter poll (see _poll_all_meters()) — refreshing meters_current every
    cycle, and writing to meters_history according to ``history``'s
    mode/cadence/cap, or immediately (for the next ``history.burst_count``
    cycles) on a meter decrease, a failed poll, or an ``anomaly=True``
    signal from the caller. A failure in ANY meter poll aborts that
    cycle's entire meter write — see _poll_all_meters()'s docstring.
    ``db_size_warning_mb`` (0 = disabled) prints a warning every cycle
    the database file is at or above that size — an early signal ahead
    of an actual full-partition write failure, not a substitute for
    _safe_commit()'s own fault reporting when one happens anyway.
    ``pool_age_alert_hours`` (0 or negative = disabled) is the same kind
    of early, repeated, non-blocking signal for validation_pool.

    Every cycle's log line reports how long the meter poll itself took
    and how many exchanges that was (``meter_poll=X.XXXs/Nlp+Mgp``: long
    polls and heartbeat general polls, counted as sent rather than as
    enabled) — this is measured wall-clock time against whatever's on
    the other end of ``client``, not a theoretical figure, so it's the
    real answer to "does the meter sweep fit in --interval on this
    hardware." Pass ``interval`` (the caller's own poll-cycle interval,
    e.g. --interval) to also get a WARNING if the meter poll alone is at
    or above it — a sign this cycle's own meter sweep doesn't leave any
    slack for the general poll or the configured sleep, and
    --skip-full-meter-sweep, --skip-table-c7-sweep,
    --skip-validation-meters-sweep is worth
    considering. ``interval=None`` (the default) skips that comparison.
    """
    now = now_fn()

    if db_size_warning_mb:
        size = db_size_fn(conn)
        if size is not None and size >= db_size_warning_mb * 1024 * 1024:
            print(
                f"[{now}] WARNING: database file is {size / (1024 * 1024):.1f} MB, at or above "
                f"--db-size-warning-mb {db_size_warning_mb} — check available space on its partition. "
                "This tool never deletes ticket/event rows to free space; see the module docstring."
            )
        # THE SECOND GUARD, AND IT IS THE ONE THAT FIRES ON A SMALL CARD.
        #
        # His decision, 2026-12-05, when asked whether 750 MB means
        # anything on a 2 GB card: *"I am not willing to take any risks,
        # also I don't want to use more than %50 of the available capacity
        # of the SD card. I prefer loud warnings when database exceeds 750
        # MB, because it's a sign that something isn't working properly.
        # Otherwise maintenance would have pruned, vacuumed and shrunk the
        # db size already. So yes, even the SD card is 16GB, i still
        # prefer 750MB size warning."*
        #
        # So the 750 MB figure is NOT a function of card size: it is a
        # tripwire that says MAINTENANCE IS NOT WORKING, and it stays
        # fixed. But his other sentence is a second rule -- never more
        # than half the card -- and on a small card the absolute tripwire
        # can be UNREACHABLE: the other agent's arithmetic, which is what
        # prompted this, is that a 2 GB card with ~600 MB free fills
        # before the database can ever reach 750 MB, so the only warning
        # would be a failed write.
        #
        # Half the card is therefore checked as well, from the real
        # filesystem rather than from an assumed image size. Both fire
        # independently: whichever is crossed first is the one that
        # matters, and on a 2 GB card that is this one at ~1 GB.
        used, total = _db_bytes_and_capacity(conn)
        if used is not None and total:
            share = used / total
            if share >= DB_SHARE_OF_CARD_WARNING:
                print(
                    f"[{now}] WARNING: the database is "
                    f"{used / (1024 * 1024):.1f} MB of a "
                    f"{total / (1024 * 1024 * 1024):.2f} GB filesystem "
                    f"({share * 100:.0f}%), at or above the "
                    f"{DB_SHARE_OF_CARD_WARNING * 100:.0f}% of card "
                    f"capacity the operator set as the limit. On a small "
                    f"card this fires BEFORE "
                    f"--db-size-warning-mb {db_size_warning_mb}, which "
                    f"such a card may never reach at all."
                )

    _check_pool_age(conn, now, max_age_hours=pool_age_alert_hours,
                    state=state, monotonic_fn=monotonic_fn)
    # Depth, which the age check above cannot see. Both run: a pool can be
    # old and full, or young and nearly empty, and only one of those stops
    # the next cashout printing.
    check_pool_depth(conn, now, min_available=pool_depth_alert, state=state)

    try:
        exception_code, attempt, rte_fields = _general_poll_with_retry(
            client, conn, now, max_attempts=general_poll_retries,
            sleep_fn=retry_sleep_fn, rte=rte,
        )
    except SASError as e:
        # A down link is measured, not just logged. One failed poll is a
        # missed byte; a run of them long enough for somebody to walk to
        # another cabinet is a different event entirely, and only the clock
        # tells them apart.
        poll_mono = monotonic_fn()
        state.general_poll_ok_this_cycle = False
        if state.gap_started_mono is None:
            state.gap_started_mono = poll_mono
        state.consecutive_poll_failures += 1
        print(
            f"[{now}] general poll failed after {general_poll_retries} consecutive attempt(s): "
            f"{type(e).__name__}: {e}"
            f" (link down {poll_mono - state.gap_started_mono:.0f}s, "
            f"{state.consecutive_poll_failures} cycle(s))"
        )
    else:
        state.general_poll_ok_this_cycle = True
        if state.gap_started_mono is not None:
            gap = monotonic_fn() - state.gap_started_mono
            print(f"[{now}] link restored after {gap:.0f}s and "
                  f"{state.consecutive_poll_failures} failed cycle(s)")
            # EVERY recovery forces an identity read, not just a long one.
            # On a USB adapter an unplug re-enumerates the device, pyserial
            # raises and the process exits into its supervisor, which comes
            # back through first_connect and reads identity at once. On a
            # BUILT-IN port -- /dev/ttyS0, which is what the lab gateway and
            # the floor units use -- the device node never goes away, so a
            # pulled cable is indistinguishable from a quiet machine and the
            # process keeps running against whatever is plugged in next.
            # This is the only thing that notices.
            #
            # It costs 2-3 long polls, against the ~150 of the full
            # interrogation below, so it is affordable on every recovery.
            state.force_identity_check = True
            state.force_identity_attempts = 0
            if gap >= comms_gap_seconds:
                # Deferred, not run here: the interrogation needs the
                # heartbeat that only exists once the meter sweep is set up,
                # and running ~150 long polls from inside the general-poll
                # handler would be a sweep nested in a sweep.
                state.interrogation_pending = gap
            state.gap_started_mono = None
            state.consecutive_poll_failures = 0
        if attempt > 1:
            print(f"[{now}] general poll recovered on attempt {attempt}/{general_poll_retries}")
        _dispatch_exception(client, conn, now, exception_code, state=state,
                            source="rte" if rte else "cycle", fields=rte_fields)

    mono_now = monotonic_fn()

    # THE MID-RUN ESCAPE, if the dispatch above asked for one. Here rather
    # than in the dispatch because this is where lockouts live and where a
    # failure has somewhere to be reported, and because the bound belongs
    # outside the hot path. See _attempt_midrun_rte_escape().
    if state.rte_escape_wanted:
        state.rte_escape_wanted = False
        _attempt_midrun_rte_escape(client, conn, state, now, mono_now)

    # Is the Table C-7 sweep due this cycle? None means it has never run in
    # this process, which forces one -- a run that polls for an hour and
    # never captures C-7 because its first cycle was not "due" would be a
    # silly way to lose the data this cadence exists to collect.
    #
    # A skipped sweep leaves the c7_* columns NULL rather than carrying the
    # previous reading forward. NULL already means "not read this cycle"
    # everywhere else in this schema (§4.4 makes unsupported and unanswered
    # indistinguishable), and copying a stale value into a fresh row would
    # make a ten-minute-old meter indistinguishable from one read a second
    # ago. The latest_c7_meters view below is how you ask for the last real
    # sweep without caring which rows those were.
    # A FAILED RTE ENABLE MUST NOT BE PERMANENT, and it used to be.
    #
    # main() enabled real time event reporting once, at startup, and on
    # SASError printed "Continuing in the ordinary polling mode" and never
    # tried again. After the power cut of 2026-11-01 the gateway was back and
    # polling in about thirty seconds; the EGM takes minutes to boot. The
    # poller came up, found nothing answering, fell back, and would have run
    # the entire soak without the real time events it was started for --
    # announced in one line at startup and invisible afterwards.
    #
    # That is the ordinary case on a floor, not an unlucky one: a gateway
    # micro-PC boots faster than a cabinet, so every mains event produces it.
    # A supervisor does not help, because the process does not exit; it runs
    # happily in the wrong mode.
    #
    # One long poll per cycle, only while it is still failing -- and while it
    # is failing the machine is not answering anything else either.
    if state.rte_wanted and not state.rte_enabled:
        try:
            client.enable_real_time_events(True)
            state.rte_enabled = True
            print(f"[{now}] RTE ENABLED (LP 0x0E) on retry: the machine is "
                  "answering now. Events arrive as Table 12.5 messages from "
                  "here on; anything before this line was collected in the "
                  "ordinary single-byte mode.")
        except SASError:
            # Not logged per cycle: the general poll below reports the same
            # silence, and two lines a cycle for one dead link is noise.
            pass
    if state.rte_wanted:
        rte = state.rte_enabled

    # Once detection has ruled, it rules. state.c7_supported is False only
    # after decide_c7_support() measured it, never by assumption.
    if state.c7_supported is False:
        table_c7_sweep = False

    # THE PLAY LOCKOUT, ARMED ONCE PER EPOCH AND RELEASED EVERY CYCLE.
    #
    # Before the sweep decisions, deliberately: a cabinet whose epoch just
    # opened should be locked out on the cycle that noticed, not the one
    # after, and play should come back on the cycle the verdict lands
    # rather than waiting for the next sweep.
    #
    # Arming is gated on the question being OPEN. An epoch change that
    # did not reopen it -- the same cabinet, same C-7 verdict -- locks
    # nobody out.
    if (disable_gaming_until_c7_verdict
            and state.c7_gate_armed_for != (state.epoch_id,)):
        # THE LINK CHECK THE STARTUP MAKES, CARRIED HERE TOO.
        #
        # 2026-11-29 22:0x. The startup refused to lock this cabinet out,
        # for exactly the right reason and in its own words:
        #
        #   no meter baseline: SASTimeoutError: got 2/28 bytes. The
        #   cabinet has not answered a long poll yet.
        #   NOT locking this cabinet out of play: ... an LP 0x01 sent
        #   into silence would be recorded as a lockout that never
        #   happened.
        #
        # Twenty-three seconds later THIS line armed it anyway, because
        # the condition that caused the refusal was not repeated here.
        # The startup deliberately clears c7_gate_armed_for so "the
        # cycle's own identity check will reopen this" -- the retry is
        # intended. It just has to carry the same test, or the refusal
        # buys nothing but a log line.
        #
        # state.last_meters, not another long poll: this runs before the
        # sweep, every cycle, and spending an LP 0x0F here to prove what
        # the last sweep already proved would be a poll per cycle for
        # ever. It is set by seed_meter_baseline() and by every
        # successful sweep, and on a cabinet that answers nothing it
        # stays empty -- which is the case this exists for.
        # state.last_meters first, then the SAME poll the startup makes.
        #
        # On a healthy cabinet last_meters is already there -- the startup
        # seed set it, or a previous sweep did -- so this costs nothing in
        # the ordinary case. It is only a cabinet with NO proven long poll
        # that pays one LP 0x0F, and that is precisely the cabinet whose
        # lockout must not be recorded as having happened.
        #
        # Calling seed_meter_baseline() rather than inventing a second
        # test: "carry the same condition" means the same function, or the
        # two drift and only one of them is ever exercised.
        link_proven = bool(state.last_meters) or seed_meter_baseline(
            client, state, now)
        if not link_proven:
            # NOT re-stamped: leave the gate open so a cabinet that comes
            # back later is still locked out when it does. Stamping it
            # here would mean one silent cycle costs the lockout for the
            # whole epoch.
            if not state.c7_link_wait_reported:
                state.c7_link_wait_reported = True
                print(f"[{now}] NOT locking this cabinet out of play yet: "
                      "no long poll has been answered on this link, so an "
                      "LP 0x01 would be recorded as a lockout that never "
                      "happened. Waiting for the cabinet to answer.")
        else:
            state.c7_gate_armed_for = (state.epoch_id,)
            state.c7_link_wait_reported = False
            if c7_question_open(state) and state.gaming_disabled_at is None:
                arm_c7_play_lockout(client, conn, state, now, mono_now,
                                    c7_verdict_timeout_seconds)
    release_c7_play_lockout(client, conn, state, now, mono_now,
                            c7_verdict_timeout_seconds)

    c7_due = table_c7_sweep and (
        table_c7_interval <= 0
        or state.last_c7_sweep is None
        or (mono_now - state.last_c7_sweep) >= table_c7_interval
    )

    # THE INTERLOCK. C-7 is the CHEAP source, not the only one: a cabinet
    # that does not answer LP 0x6F still has most of those meters behind
    # the 39 single polls, which then become the only way to reach them.
    # So a cadence that is right alongside C-7 is wrong without it.
    # A C-7 THAT DECODES WRONG IS WORSE THAN NO C-7, AND WAS BEING TREATED
    # BETTER. This read `c7_supported is False` alone until 2026-11-29.
    # A cabinet that ignores LP 0x6F reverts both cadences to every cycle,
    # correctly -- but one that ANSWERS and disagrees
    # (c7_verified is False) kept the 593s and 293s cadences while its own
    # values were no longer trusted for money. The LP 0x2F fallback covers
    # the sixty meters C-7 is the only source for; it does NOT cover the
    # validation meters at 0x80-0x93, because LP 0x50 does. So a lying
    # cabinet got those quantities every 293s where a silent one got them
    # every cycle. Both verdicts now revert.
    if state.c7_supported is False or state.c7_verified is False:
        full_interval, validation_interval = 0.0, 0.0
    else:
        full_interval, validation_interval = (full_meter_interval,
                                              validation_meters_interval)

    full_due = full_meter_sweep and (
        full_interval <= 0
        or state.last_full_sweep is None
        or (mono_now - state.last_full_sweep) >= full_interval
        # WHILE THE CABINET IS LOCKED OUT, SWEEP EVERY CYCLE.
        #
        # The verdict now needs a single-meter pair, and those come only
        # from the full sweep -- 39 long polls, every 593s. Waiting out
        # that cadence would mean a verdict that arrives ten minutes
        # after the lockout released.
        #
        # Gated on the LOCKOUT, not merely on being unverified, and that
        # distinction is the whole safety of it. 39 extra polls take a
        # cycle from ~20s to ~45s; on a cabinet locked out of play that
        # costs nothing, because nothing is happening and no events are
        # queueing. On a cabinet still being PLAYED it would be a 45s
        # blind window against a 67-deep queue, which is the arithmetic
        # that destroys events rather than delaying them. So a played
        # cabinet keeps the 593s cadence and reaches its verdict through
        # the outstanding-pairs path instead.
        or state.gaming_disabled_at is not None
        # AND WHILE A PROVISIONAL VERDICT IS WAITING FOR REAL NUMBERS.
        #
        # Operator, 2026-11-29: "we may schedule a c7 verification right
        # after the first cashout after games played, games won, games
        # lost, coin in and coin out meters moved."
        #
        # Gated on the meters having MOVED, not merely on being
        # provisional: before they move there is nothing new to compare
        # and 39 extra polls a cycle would buy a freshly cleared cabinet
        # precisely nothing. After they move, the pairs are settleable
        # and the next quiet cycle should get them -- and a cashout is
        # both the money completing a full path and the cabinet going
        # quiet, which is why it is the right trigger rather than
        # waiting for the 593s cadence to coincide with silence.
        or (state.c7_provisional
            # state.last_meters, not this cycle's values: the sweep
            # decision is taken BEFORE the meters are read. The previous
            # cycle's reading is enough -- if play has happened, it
            # already saw it, and one cycle of latency on a question
            # that has been open since the cabinet was cleared is
            # nothing.
            and provisional_meters_moved(state, state.last_meters or {}))
    )
    validation_due = validation_meters_sweep and (
        validation_interval <= 0
        or state.last_validation_sweep is None
        or (mono_now - state.last_validation_sweep) >= validation_interval
        # THE PROVISIONAL PERIOD SWEEPS EVERY CYCLE. Operator, 2026-11-29:
        # "relax the wait, not the standard."
        #
        # A verdict needs at least one validation pair compared on a QUIET
        # cycle, and at 293s that pair is comparable about one cycle in
        # twenty-four. Worse, the one cycle guaranteed to read it is the
        # interrogation -- which follows a restart, is draining the queue
        # the restart filled, and is therefore the cycle least likely to
        # be quiet. Measured on asset 246: the interrogation read it at
        # 00:36:57 while draining at 182%, the cabinet then sat perfectly
        # still for ten cycles reaching no verdict, and VERIFIED landed at
        # 00:41:50 when the next window came round. Three minutes on an
        # IDLE cabinet; on one played half the time every further window
        # is a coin flip.
        #
        # 12 extra long polls (40lp against 28lp, ~20s against the 16s
        # already spent), strictly bounded: it ends at the verdict, and a
        # new epoch reopening the question reopens this with it. Not one
        # of the sixteen pairs is relaxed -- only the cadence, which was
        # tuned for steady-state polling rather than for a cabinet still
        # being interrogated.
        #
        # `and not draining` is applied at every consumption site, so the
        # boost cannot lengthen a cycle that is already behind on events.
        or state.c7_verified is None
    )

    heartbeat_codes: list = []
    # Only the main sweep's heartbeat samples credits. The interrogation
    # heartbeats deliberately do not: an interrogation is already ~150 long
    # polls and the one thing it must not do is get longer.
    credit_sampler = (_make_credit_sampler(client, conn, credit_poll_every,
                                           state=state)
                      if credit_poll_every > 0 else None)
    request_servicer = (_make_request_servicer(
                            client, conn, state,
                            allow_server_aft=allow_server_aft)
                        if serve_host_requests else None)
    heartbeat = _make_heartbeat(client, conn, now, heartbeat_codes,
                                rte=rte, state=state,
                                credit_sampler=credit_sampler,
                                request_servicer=request_servicer)

    # DRAIN PRIORITY. Decided from the LAST cycle's measured rate, because
    # this cycle's is not known until its sweep has run -- and the sweep is
    # the thing being decided about.
    #
    # THE 8 GROUPED POLLS ARE NOT DEFERRED. They carry coin in, coin out
    # and games played, which every reconciliation window anchors to, and
    # they are 8 exchanges against the 64 that are deferred. A burst must
    # not leave the window with no meter sample at all; it may leave it
    # with a coarser one.
    #
    # THE ONE EXCEPTION IS A SINGLE CYCLE, and it is about engagement
    # rather than priority. His rule, 2026-12-05: "Abandon mid sweep
    # grouped money meters to let drain-fast-poll engage; after it is
    # engaged, don't defer grouped money meters again." A grouped poll
    # under heavy pre-emption holds the wire for seconds, and the fast
    # poll rate cannot be applied until the sweep ends -- so that one
    # sweep drops out mid-group, the rate goes on, and from the next
    # cycle the grouped meters are read as usual. See poll_core().
    draining = drain_priority and _should_drain(state)
    if draining != state.draining:
        print(f"[{now}] drain priority {'ON' if draining else 'OFF'}: "
              f"{state.last_event_rate:.2f} events/s against the "
              f"{(state.baseline_capacity or state.last_capacity):.1f}/s "
              f"BASELINE budget. "
              + ("Deferring the optional meter sweeps; coin in, coin out "
                 "and games played still read every cycle, and the ticket "
                 "validation pool is never deferred."
                 if draining
                 else ("Resuming the full sweep."
                       + (f" {state.drain_sweeps_abandoned} sweep(s) were "
                          "abandoned mid-group to engage the fast poll."
                          if state.drain_sweeps_abandoned else ""))))
    if draining != state.draining and drain_fast_poll:
        _apply_drain_poll_rate(client, state, now, want_fast=draining,
                               fast_interval=drain_fast_poll_interval,
                               fallback_interval=drain_fast_poll_fallback)
    if draining and not state.draining:
        state.drain_sweeps_abandoned = 0
    state.draining = draining
    if draining:
        state.drain_cycles += 1

    # What C-7 said about the 60 money meters, when the fallback read them
    # too. Empty unless the provisional period is running both.
    # A DIFFERENT CABINET, OR THE SAME ONE CLEARED, EARNS ITS OWN TRUST.
    # Checked here rather than at each open_epoch() so no call site can
    # be forgotten, and before the fallback gate below reads the verdict.
    if state.c7_verified_epoch != state.epoch_id:
        # A NEW EPOCH IS NOT NECESSARILY A NEW CABINET, and until
        # 2026-11-29 this line treated it as one. An epoch ends when
        # OBSERVATION breaks -- a cable out for forty seconds opens
        # `comms_restored` on a machine that never changed -- so a
        # verdict measured on that cabinet was being thrown away for a
        # gap in our own records. The stored verdict is keyed on the
        # cabinet, so a restore here keeps it across the gap and a RAM
        # clear, which deletes the row, still forfeits it.
        if not restore_c7_verdict(conn, state, now):
            state.c7_verified, state.c7_disagreements = None, 0
        state.c7_verified_epoch = state.epoch_id

    c7_said: dict = {}
    c7_from_fallback: set = set()
    # Filled by the C-7 sweep with what the machine declared each meter's
    # capacity to be, and stored below against the open epoch.
    c7_sizes: dict = {}
    # DECIDED ONCE, HERE, because the verdict can flip DURING this cycle.
    # Evaluating the same expression again at the bottom to report the
    # poll count read state.c7_verified AFTER verification had set it, so
    # the one cycle that actually ran the fallback was the one cycle that
    # did not count it: 28 polls reported as 22, on the floor gateway at
    # 2026-11-28T23:39:16.
    c7_fallback_due = ((state.c7_supported is False
                        or (state.c7_verified is not True and c7_due))
                       and not draining)
    polls_made = [0]
    # ONE PROBE INSTANCE, SHARED. Two calls to _live_drain_probe() would
    # each carry their own sweep start time, so the grouped-meter guard
    # and the optional-sweep guard would be measuring different windows
    # of the same sweep.
    _drain_probe = (
        _live_drain_probe(
            state, monotonic_fn(), monotonic_fn=monotonic_fn,
            on_probe_fire=(lambda rate, secs, beat, pre: print(
                f"[{now}] drain priority ON (mid-sweep probe): "
                f"{rate:.2f} events/s over the first {secs:.1f}s of "
                f"this sweep ({beat} via the heartbeat + {pre} "
                f"pre-empted), against the "
                f"{(state.baseline_capacity or state.last_capacity):.1f}/s "
                "BASELINE budget. Abandoning the rest of the optional "
                "sweep now rather than at the next cycle; coin in, coin "
                "out and games played still read every cycle.")),
            on_fire=((lambda: _apply_drain_poll_rate(
                client, state, now, want_fast=True,
                fast_interval=drain_fast_poll_interval,
                fallback_interval=drain_fast_poll_fallback))
                if drain_fast_poll else None))
        if drain_priority else None)

    # THE GROUPED-METER GUARD, armed on a narrower condition than the
    # optional one. His rule, 2026-12-05: "Abandon mid sweep grouped money
    # meters to let drain-fast-poll engage; after it is engaged, don't
    # defer grouped money meters again."
    #
    # So: only while the fast poll has NOT engaged, and only when there is
    # a fast poll to engage. `fast_poll_active` is checked FIRST, before
    # the probe is called, because calling the probe is what engages the
    # rate -- once it has, this guard disarms itself and the grouped money
    # meters are read every cycle for the rest of the episode.
    _core_guard = (
        (lambda: (not state.fast_poll_active) and bool(_drain_probe()))
        if (_drain_probe is not None and drain_fast_poll) else None)
    try:
        values = _poll_all_meters(
            client,
            now=now,
            polls_made=polls_made,
            on_preempted=state.count_preempted_event,
            burst_preemptions=burst_preemptions,
            give_up_optional=_drain_probe,
            give_up_core=_core_guard,
            heartbeat=heartbeat,
            heartbeat_every=heartbeat_every,
            full_sweep=full_due and not draining,
            table_c7_sweep=c7_due and not draining,
            # THE PROVISIONAL PERIOD RUNS BOTH. Operator, 2026-11-28:
            # "after meter reset it will be impossible to cross check
            # because all meters will be 0. That should be the
            # provisional period, until bill in test is done... until
            # meters move, c7 and it's fallback both will work together,
            # once cross check is successful, c7 only."
            #
            # What bounds it is their procedure, not a timer: a RAM clear
            # is always followed by bill in, ticket out, ticket in -- and
            # those three move total_credits_from_bills_accepted,
            # total_ticket_out_credits and total_ticket_in_credits, all
            # of which are in the 60. The test that proves the cabinet
            # works is the test that ends the provisional period.
            #
            # PAIRED WITH THE C-7 SWEEP, not run on its own cadence. A
            # provisional cycle that read no C-7 has nothing to compare
            # against, and firing six polls on a cycle the cadence meant
            # to be cheap would throw away exactly what the cadence
            # bought. A cabinet with NO C-7 at all is the other case:
            # there is nothing to pair with, so it runs whenever the
            # sweep would have.
            c7_money_fallback=c7_fallback_due,
            c7_said=c7_said,
            c7_from_fallback=c7_from_fallback,
            c7_sizes=c7_sizes,
            validation_meters_sweep=validation_due and not draining,
            last_accepted_bill_poll=last_accepted_bill_poll and not draining,
        )
    except _MeterSweepAbandoned as abandoned:
        # NO ROW FOR THIS ONE CYCLE. The sweep dropped out mid-group so the
        # fast poll could be applied now rather than seconds from now, so
        # there is nothing complete to write -- and a row whose money
        # columns were half-read would be worse than no row: four separate
        # NULL-handling faults on this project have come from a value that
        # was absent being read as something other than absent. A missing
        # row is a cadence gap, which every consumer already handles,
        # because a gateway restart makes one.
        #
        # ONE CYCLE, NOT THE EPISODE. From the next cycle the grouped money
        # meters are read again -- his rule, 2026-12-05 -- so the gap is a
        # single sample, and the meters are cumulative, so the next one
        # still reconciles across it.
        #
        # THE RATE STILL HAS TO BE MEASURED HERE, and forgetting it would
        # recreate the 2026-11-13 fault exactly: drain priority read a
        # saturated channel as silent, turned OFF, resumed the full sweep,
        # and flapped ON/OFF four times in ninety seconds while a cashout
        # went to handpay. A cycle that collects nothing because it polled
        # nothing must not be read as a quiet cabinet.
        mono_abandon_end = monotonic_fn()
        _window = _event_window(state, mono_abandon_end,
                                mono_abandon_end - mono_now)
        if _window > 0:
            state.last_event_rate = max(
                state.events_seen_live, state.events_this_cycle) / _window
        state.drain_sweeps_abandoned += 1
        # ONE LINE PER EPISODE, not per cycle. With the fast poll engaged
        # a burst is tens of cycles a second; the count goes on the drain
        # OFF line instead.
        if state.drain_sweeps_abandoned == 1:
            print(f"[{now}] {abandoned}. No meters_history row for this "
                  "cycle; the grouped money meters are read again from "
                  "the next one (operator, 2026-12-05).")
        return
    except _MeterPollFailure as failure:
        # Read once; also the window end passed to _event_window() below.
        mono_fail_end = monotonic_fn()
        meter_poll_elapsed = mono_fail_end - mono_now
        # A DEAD LONG POLL IS A DEAD LINK, AND IT STARTS THE GAP CLOCK.
        #
        # Operator, 2026-11-17, stating the rule after a five-second cable
        # pull went unnoticed: 'clean rule "meters poll failed after
        # 1.000s (send_meters_10_through_15): SASTimeoutError: got 0/2
        # bytes before timeout" should trigger interrogation (am i
        # wrong)'. He is not wrong.
        #
        # Until now the gap clock started ONLY in the general poll's
        # except branch. So a cable pull that the general poll's retry
        # budget absorbed -- or that fell between general polls -- left
        # the meter sweep timing out loudly while the thing built to
        # notice link outages watched a different signal. No gap, no
        # "link restored", no forced identity check. The 2026-11-15 rule
        # that a reconnect must re-identify the cabinet did not fire,
        # because nothing told it a disconnect had happened.
        #
        # WHY IT IS GUARDED ON is_known_good, and this is the whole
        # subtlety: §4.4 requires a machine to ignore a long poll it does
        # not support SILENTLY, which is byte-for-byte identical to a
        # dead link. On a cashless cabinet send_current_hopper_status
        # times out forever and always will. A poll that has ANSWERED
        # BEFORE is different: the cabinet proved it supports that poll,
        # so silence now is the link and not the feature set.
        #
        # Starting the clock is all this does. The existing recovery path
        # then owns everything that follows -- "link restored after Ns",
        # force_identity_check on ANY recovery, and the full
        # interrogation past --comms-gap-seconds. Re-using it beats
        # duplicating the decision in two places that could drift.
        # REFUSING IS NOT DISCONNECTED, AND THE GENERAL POLL KNOWS WHICH.
        #
        # 2026-11-30, asset 246 sitting in a handpay lockup. The cabinet
        # answered EVERY general poll and refused LP 0x0F, so this branch
        # started the gap clock, the general poll's recovery branch cleared
        # it, and the pair repeated every 4.03 seconds for as long as the
        # lockup lasted:
        #
        #   link restored after 4s and 0 failed cycle(s)
        #   send_meters_10_through_15 ... treating this as the link going down
        #   meters poll failed ... got 0/26 bytes before timeout
        #
        # "Restored after 4s and 0 failed cycle(s)" is the giveaway: it
        # recovered from an outage in which no cycle failed, because there
        # was no outage. Three lines and a forced identity re-read, fifteen
        # times a minute, indefinitely -- and EVERY handpay and jackpot on
        # every cabinet does this.
        #
        # The comment above distinguishes two cases: §4.4 silence from an
        # unsupported poll, and a dead link. There is a THIRD, and it is
        # the common one on a floor: the poll is supported, the link is up,
        # and the CABINET'S STATE means it will not answer right now.
        #
        # Gating on the general poll alone would break what this was
        # written for -- a cable pull the general poll's retry budget
        # absorbs, which is exactly when the general poll looks fine. So
        # the discriminator is PERSISTENCE. A pull is transient: either the
        # general poll fails too within a cycle or two, or the long poll
        # comes back. A lockup repeats, identically, for as long as
        # somebody takes to pay the customer.
        known_good = (isinstance(failure.original, SASTimeoutError)
                      and not isinstance(failure.original, SASPreempted)
                      and METER_SUPPORT.is_known_good(failure.poll_name))
        refusing = note_refused_poll(state, failure.poll_name, known_good)
        if refusing and multibyte_link_looks_down(state):
            # EVERY long poll is being refused, not one. That is not a
            # cabinet state, it is a link that carries single bytes and
            # nothing longer -- so the gap clock MUST start, exactly as it
            # would for a dead link, and a recovery must re-read identity.
            #
            # This branch exists because its absence cost eight hours on
            # 2026-11-30: the poller sat through 709 consecutive meter-poll
            # failures printing "the link is up" because each poll was
            # judged on its own. See DISTINCT_POLLS_REFUSED_BEFORE_LINK_FAULT.
            if not state.multibyte_link_reported:
                state.multibyte_link_reported = True
                in_streak = sorted(
                    name for name, count in state.refused_poll_streak.items()
                    if count >= REFUSED_POLL_STREAK_BEFORE_NOT_A_LINK_FAULT)
                detail = (
                    f"{len(in_streak)} DIFFERENT known-good long polls are "
                    f"all being refused while general polls keep answering "
                    f"({', '.join(in_streak)}). One poll refused is a cabinet "
                    "in a lockup; all of them refused is a LINK THAT CANNOT "
                    "CARRY MULTI-BYTE FRAMES. Treating this as the link "
                    "going down: the gap clock starts here and a recovery "
                    "re-reads identity. A bus that passes general polls can "
                    "still fail every long poll -- check the wire, not the "
                    "cabinet, and run wire_diagnostics with the SAS cable "
                    "UNPLUGGED first: every count must read zero.")
                print(f"[{now}] {detail}")
                _record_poll_error(conn, now, failure.poll_name,
                                   "MultiByteFramesNotCarried", detail)
            if state.gap_started_mono is None:
                state.gap_started_mono = mono_now
        elif refusing:
            # SAID ONCE, not fifteen times a minute. The condition can last
            # as long as an attendant takes to arrive.
            if failure.poll_name not in state.refused_poll_reported:
                state.refused_poll_reported.add(failure.poll_name)
                detail = (
                    f"{failure.poll_name} has been refused on "
                    f"{state.refused_poll_streak[failure.poll_name]} "
                    "consecutive cycles while GENERAL POLLS KEEP ANSWERING. "
                    "The link is up; this cabinet is declining one long "
                    "poll, which is what a machine in a handpay or jackpot "
                    "lockup does. NOT treating it as a link outage, so no "
                    "gap clock and no forced identity re-read. This is said "
                    "once; the next success is silent.")
                print(f"[{now}] {detail}")
                _record_poll_error(conn, now, failure.poll_name,
                                   "PollRefusedNotLinkDown", detail)
        elif known_good and state.gap_started_mono is None:
            state.gap_started_mono = mono_now
            print(f"[{now}] {failure.poll_name} has answered before and "
                  "answered nothing now: treating this as the link going "
                  "down, not as an unsupported poll. The clock starts "
                  "here; a recovery re-reads identity.")
        # THE RATE MUST BE UPDATED HERE TOO.
        #
        # This path returns early, before the headroom block that records
        # last_event_rate / last_capacity. So on 2026-11-09T00:18 a burst
        # failed three sweeps in a row and _should_drain() kept reading the
        # last SUCCESSFUL cycle's 25% -- the condition that should trigger
        # drain mode was the condition preventing the trigger from being
        # computed. A pre-empted sweep is the strongest evidence of a burst
        # there is, and it was the one the decision could not see.
        _pace = getattr(getattr(client, "transport", None),
                        "_min_poll_interval", 0.0) or 0.0
        state.last_capacity = (1.0 / _pace) if _pace > 0 else 0.0
        _window = _event_window(state, mono_fail_end, meter_poll_elapsed)
        if _window > 0:
            state.last_event_rate = max(
                state.events_seen_live + state.preempted_events_live,
                state.events_this_cycle
            ) / _window
        # A 24-REISSUE PRE-EMPTION IS A BURST. Act on it here, not next
        # cycle.
        #
        # Operator, 2026-11-09: "it moved almost 30 seconds after button
        # burst." The burst hit send_meters_10_through_15 -- one of the 8
        # GROUPED polls, which run first and AT THE TIME carried no
        # give_up_optional() probe, because they were never deferred. So
        # the cycle died 20.4s into that poll's reissues, before any probe
        # point existed, and drain mode waited for the next cycle's
        # decision. (They carry one now: poll_core(), on his rule of
        # 2026-12-05 -- but only until --drain-fast-poll has engaged,
        # which is the whole purpose of it. This branch is still what
        # catches a burst that pre-empts the FIRST grouped poll, where
        # nothing has measured anything yet.)
        #
        # SASPreempted after the full retry budget is not ambiguous: 24
        # real time events arrived in place of one reply. Entering drain
        # mode on it costs nothing if the burst is over -- the next cycle
        # measures a quiet machine and leaves again -- and saves ~30
        # seconds when it is not. It also makes the NEXT pre-emption's
        # reissues run at 40 ms instead of 300 ms, which is where most of
        # those 20.4 seconds went.
        if drain_priority and isinstance(failure.original, SASPreempted):
            if not state.draining:
                state.draining = True
                print(f"[{now}] drain priority ON (a long poll was "
                      f"pre-empted {failure.original.events_collected} "
                      f"time(s) — that is a burst, not a decision to defer "
                      f"to the next cycle).")
            if drain_fast_poll:
                _apply_drain_poll_rate(
                    client, state, now, want_fast=True,
                    fast_interval=drain_fast_poll_interval,
                    fallback_interval=drain_fast_poll_fallback)
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, failure.poll_name, type(failure.original).__name__, str(failure.original),
             current_epoch_id(conn)),
        )
        _safe_commit(conn, now)
        state.burst_remaining = max(state.burst_remaining, history.burst_count)
        print(
            f"[{now}] meters poll failed after {meter_poll_elapsed:.3f}s ({failure.poll_name}): "
            f"{type(failure.original).__name__}: {failure.original}"
        )
        # DRAIN BEFORE RETURNING, which this did not do until 2026-11-06.
        #
        # A failed sweep used to return straight out of the cycle, past the
        # drain_rte_events() call near the end. The events were not lost --
        # the client holds them in its pending list until somebody drains it
        # -- but they sat there until the NEXT cycle and were written with
        # that cycle's timestamp, up to a full sweep later.
        #
        # The failure that skips the drain is a §12.3 pre-emption burst, and
        # a pre-emption burst is by definition the moment the machine has
        # the most queued. So the one cycle that collected the most events
        # was the one that filed them last and timed them worst, and the
        # operator's button-pressing at 21:02 is exactly that case: two
        # polls each burned all 24 reissues, and every event either of them
        # carried off the machine waited for the following cycle.
        #
        # Nothing here depends on that being the start/end gap's cause -- it
        # is not proven to be -- but a drain that runs only on the happy
        # path is wrong on its own terms.
        if rte:
            stranded = client.drain_rte_events()
            for event in stranded:
                _dispatch_exception(client, conn, event.arrived_at or now,
                                    int(event.code), state=state,
                                    source="rte-interleaved",
                                    fields=(event.fields or None))
            if stranded:
                print(f"[{now}] {len(stranded)} event(s) collected during the "
                      f"failed sweep were still filed")
                # RECOMPUTE THE RATE. The counters above are the whole
                # evidence of the burst, and the rate was computed before
                # they existed.
                #
                # Operator, 2026-11-13: "drain priority didn't work as it
                # was supposed to be". He is right, and his own log carries
                # the proof -- the SAME burst reported 0.10 events/s at
                # 21:18:59 and 126.85 events/s at 21:19:53.
                #
                # The failure path sets last_event_rate near the top, then
                # files these stranded events further down. So the rate was
                # 1 event over a 9.613 s sweep = 0.10/s, i.e. 2% of the
                # 5.0/s budget -- under DRAIN_LEAVE_FRACTION, so the next
                # cycle turned drain priority OFF, resumed the full sweep,
                # and was pre-empted 24 times again. ON, OFF, ON, OFF, four
                # times in ninety seconds, while a cashout went to handpay.
                #
                # The real figure is 48 events over 9.613 s = 4.99/s, which
                # is 99.9% of the budget. The metric was discarding its own
                # evidence: a saturated channel COLLECTS almost nothing
                # precisely because the long poll is stalled, so measuring
                # collection throughput reads a burst as silence.
                _window = _event_window(state, mono_fail_end,
                                        meter_poll_elapsed)
                if _window > 0:
                    state.last_event_rate = max(
                        state.events_seen_live, state.events_this_cycle
                    ) / _window
        return

    # THE DECLARED CAPACITIES, stored as soon as the sweep returns.
    #
    # Here rather than further down because everything below reads the
    # METERS, and a reader correcting a rollover needs the width to be in
    # the database no later than the reading it applies to. A failed sweep
    # returns early above and never reaches this line, which is correct: a
    # chunk that did not answer declared nothing.
    #
    # `state.epoch_id` first and the table as the fallback, the order every
    # stamp in this module uses. With no epoch at all there is nothing a
    # width can belong to, and record_meter_capacities drops it rather
    # than guessing -- the sizes are re-declared on every sweep, so the
    # cost of dropping one is a cycle.
    if c7_sizes:
        gained = record_meter_capacities(
            conn, now, state.epoch_id if state.epoch_id is not None
            else current_epoch_id(conn), c7_sizes)
        if gained:
            print(f"[{now}] recorded {gained} meter capacit"
                  f"{'y' if gained == 1 else 'ies'} the machine itself "
                  "declared (§7.21b size bytes). A rollover modulus is "
                  "10 ** digits PER METER, never a constant 100,000,000.")

    # Only a cycle that actually READ C-7 consumes the cadence. Two ways a
    # due sweep does not happen, and both must leave the cadence alone:
    #
    # A FAILED POLL. On a flapping link the next cycle would be "not due",
    # and C-7 could go unread indefinitely while the log filled with
    # failures that each looked individually harmless. Handled by the early
    # return above, which never reaches this line.
    #
    # A DRAIN. The call site reads `c7_due and not draining` -- under drain
    # priority the sweep is deferred, not performed -- while this line read
    # `c7_due` alone and stamped it as done. C-7 then waited another FULL
    # interval: 300s on the floor unit. The operator's floor gateways run
    # --drain-priority permanently, because it is what keeps real time
    # events from being lost, so every busy spell silently cost a C-7 read
    # and the next one was 5 minutes behind a machine that was mid-play.
    # Worse, drains cluster: the cabinet is busiest exactly when C-7 keeps
    # coming due, so the starvation repeats rather than averaging out.
    #
    # THE RULE THIS FILE KEEPS RELEARNING, now three times (the "22polls"
    # label, the "60lp" label, and this): a cadence or a count must be
    # computed from THE SAME EXPRESSION THE CALL SITE USES, never from a
    # subset of its terms. `c7_due` is the decision to sweep; `c7_due and
    # not draining` is the sweep. Only the second one happened.
    # `state.draining` HERE, NOT `draining`. Both are needed and they are
    # not the same question: `draining` was the decision at the top of the
    # cycle, `state.draining` includes the mid-sweep probe firing. A sweep
    # the probe abandoned has NOT happened, and stamping it resets the
    # cadence on a read that never completed.
    #
    # Measured on asset 246: the 01:05:55 sweep was abandoned after about
    # a tenth of its polls, was stamped anyway, and the next full sweep
    # therefore came 606 seconds later instead of being retried on the
    # next quiet cycle. With the eight single-meter pairs now kept
    # outstanding past the verdict, that is the difference between drop
    # and jackpot being checked and being owed indefinitely.
    swept = not state.draining
    if c7_due and swept:
        state.last_c7_sweep = mono_now
    # THE SAME EXPRESSION THE CALL SITE USES, for the same reason. See the
    # paragraph above: `X_due` is the decision, `X_due and not draining` is
    # the sweep, and stamping the first would make a drained cycle count as
    # a sweep that never happened.
    if full_due and swept:
        state.last_full_sweep = mono_now
    if validation_due and swept:
        state.last_validation_sweep = mono_now

    # VERIFY. On the cycles where both paths read, the nine meters they
    # share must agree. C-7 is the primary source now, so the single-meter
    # sweep's remaining job is to be a second opinion -- and a second
    # opinion nobody compares is just more polling.
    if full_due and c7_due and not draining and values is not None:
        for single, a, b, moved in crosscheck_single_against_c7(
                values, state.last_meters, c7_sizes):
            message = (f"{single}={a} but its Table C-7 twin reads {b}, a "
                       f"difference of {abs(a - b)} while the meter moved "
                       f"{moved} this cycle. Two reads of one meter cannot "
                       "both be right; suspect a decoding error or a "
                       "cabinet that answers differently on each path.")
            print(f"[{now}] METER DISAGREEMENT: {message}")
            try:
                conn.execute(
                    "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                    "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                    (now, single, "MeterDisagreement", message,
                     current_epoch_id(conn)))
                _safe_commit(conn, now)
            except sqlite3.Error:
                pass

    # Decide C-7 capability from the sweep that just ran, not from a probe.
    # values is what the machine actually answered this cycle.
    if c7_due and not draining and values is not None:
        decide_c7_support(state, values, now, conn,
                          probation_minutes=c7_probation_minutes,
                          mono_now=mono_now,
                          # state.draining is True only if the mid-sweep
                          # probe fired, since `draining` was False at the
                          # top. That means the C-7 chunks were abandoned.
                          sweep_completed=not state.draining,
                          from_fallback=c7_from_fallback,
                          c7_said=c7_said)
        # Does it AGREE, not merely answer. Needs the full sweep in the
        # same row, so it only reaches a verdict on a cycle that ran both.
        if state.c7_supported is not False and not state.draining:
            # utc_now(), NOT the cycle's `now`. Fifth of this family:
            # `now` is stamped at the START of a cycle and this runs after
            # the sweep, so VERIFIED at 19:13:48 and the GIVEN BACK it
            # triggered at 19:14:07 read nineteen seconds apart when they
            # were simultaneous. A log nobody can order is a log nobody
            # can reconstruct an incident from.
            verify_c7_against_full_meters(
                state, values, utc_now(), conn, c7_said=c7_said,
                sizes=c7_sizes,
                quiet=not machine_moved_this_cycle(state, values))
            # GIVE PLAY BACK ON THE CYCLE THAT DECIDED, NOT THE NEXT ONE.
            #
            # Operator, 2026-11-29: "as soon as a verdict is reached, we
            # won't wait whole 90 seconds. Machine will immediately be
            # enabled for gaming."
            #
            # The gate at the top of the cycle runs BEFORE the sweep, and
            # the verdict is reached AFTER it -- so a release checked only
            # there waits out one whole cycle of a cabinet that is already
            # decided. Measured on asset 246: VERIFIED at 02:04:25, play
            # given back at 02:04:46. TWENTY-ONE OF THE SIXTY-ONE SECONDS
            # OF LOCKOUT WERE AFTER THE ANSWER WAS KNOWN -- a third of the
            # downtime, for nothing, and the provisional cycles are the
            # long ones (40lp, ~19s) precisely because the question is
            # still open.
            #
            # Cheap and safe to check twice: release_c7_play_lockout()
            # returns at once unless this gateway holds a lockout, so on
            # every other cycle this costs one comparison.
            # monotonic_fn() LIVE, NOT mono_now. The operator caught this
            # on his own wristwatch: "machine went out of service for 45
            # seconds" against a log line that said 10.4s.
            #
            # `now` and `mono_now` are taken at the START of a cycle. This
            # release runs at the END, after the sweep -- 38.3s of it on
            # the run that exposed this -- so the stale clock under-reports
            # the lockout by a whole sweep. And the TIMEOUT is computed
            # from the same value, so a 90s bound measured at cycle start
            # can really run 90 + sweep, about 136s at the interrogation
            # sweep's length. A hard bound that is soft by the length of
            # whatever just ran is not a bound.
            # Guarded, so the clock is not read on the overwhelming
            # majority of cycles that hold no lockout: monotonic_fn() is
            # injectable and a needless call per cycle is a needless tick
            # in every test that measures one.
            if state.gaming_disabled_at is not None:
                release_c7_play_lockout(client, conn, state, utc_now(),
                                        monotonic_fn(),
                                        c7_verdict_timeout_seconds)

    # A gap long enough for the cable to have moved. Run here, after the
    # sweep, so the heartbeat is available to keep the exception queue
    # draining through ~150 long polls of interrogation.
    if state.interrogation_pending is not None:
        gap = state.interrogation_pending
        state.interrogation_pending = None
        print(f"[{now}] link was down {gap:.0f}s (>= {comms_gap_seconds:.0f}s): "
              "interrogating the machine before trusting anything else")
        try:
            # The continuity chain cannot survive a gap: play carried on
            # while nobody was polling, so the next game start will show a
            # coin-in jump that is NOT a lost event. Forgetting the previous
            # reading is what stops this crying wolf after every reboot and
            # every pulled cable -- which is precisely the exemption the
            # operator stated: "unless gateway lost communication due to a
            # reboot or faulty sas cable."
            if state.last_game_start_coin_in is not None:
                print(f"[{now}] continuity chain reset across the comms gap: "
                      f"play during it is not a lost event")
            state.last_game_start_coin_in = None
            state.last_game_start_at = None
            # THE HOOK BELONGS ON THIS PATH TOO, and its absence here was
            # the other half of the 2026-11-30 defect. first_connect has
            # carried it since the early-release work; comms_restored
            # never did, so a reconnection could not release play on a
            # restored verdict and always waited out the full C-7 sweep.
            def _release_on_restore(_identity, _now=now) -> None:
                if state.gaming_disabled_at is None:
                    return
                if restore_c7_verdict(conn, state, utc_now()):
                    release_c7_play_lockout(client, conn, state, utc_now(),
                                            monotonic_fn(),
                                            c7_verdict_timeout_seconds)

            interrogate(client, conn, state, now, reason="comms_restored",
                        gap_seconds=gap,
                        heartbeat=_make_heartbeat(client, conn, now,
                                                  heartbeat_codes, rte=rte,
                                                  state=state),
                        monotonic_fn=monotonic_fn,
                        on_identity_known=_release_on_restore)
        except SASError as e:
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, "interrogate(comms_restored)", type(e).__name__, str(e),
                 current_epoch_id(conn)))
            _safe_commit(conn, now)
            print(f"[{now}] interrogation failed: {type(e).__name__}: {e}")

    # Anything the heartbeats drained is handled now -- see _make_heartbeat()
    # for why it is deferred rather than acted on inside the sweep.
    #
    # AFTER the comms-restored interrogation above and BEFORE the options
    # re-read below, deliberately: a 0x3C found by a heartbeat in this sweep
    # should be acted on in this cycle, not the next one.
    for code, hb_fields, hb_source, hb_at in heartbeat_codes:
        print(f"[{hb_at}] exception 0x{code:02X} drained during the meter "
              f"sweep: {describe_exception(code)}")
        # Table A-1's own name for a handful of codes misleads a reader badly
        # enough to have cost this project days. The spec name is what gets
        # logged; this is what a person needs beside it.
        _clarify = clarify_exception(code)
        if _clarify:
            print(f"    ^ {_clarify}")
        _dispatch_exception(client, conn, hb_at, code, source=hb_source,
                            state=state, fields=hb_fields)

    # Exception 0x3C said the operator changed options. Re-read the
    # configuration and find out WHAT, because the exception does not say.
    #
    # Deferred to here for the same reason the comms-restored interrogation
    # is: it is ~150 long polls, and the dispatcher that set the flag can
    # have been running from inside the sweep above.
    if state.options_change_pending is not None:
        seen_at = state.options_change_pending
        state.options_change_pending = None
        previous = conn.execute(
            "SELECT id FROM interrogations ORDER BY id DESC LIMIT 1").fetchone()
        print(f"[{now}] re-reading the configuration after the 0x3C seen at "
              f"{seen_at}")
        try:
            interrogate(client, conn, state, now, reason="options_changed",
                        heartbeat=_make_heartbeat(client, conn, now,
                                                  heartbeat_codes, rte=rte,
                                                  state=state),
                        monotonic_fn=monotonic_fn)
        except SASError as e:
            conn.execute(
                "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
                "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
                (now, "interrogate(options_changed)", type(e).__name__, str(e),
                 current_epoch_id(conn)))
            _safe_commit(conn, now)
            print(f"[{now}] configuration re-read failed: {type(e).__name__}: {e}")
        else:
            current = conn.execute(
                "SELECT id FROM interrogations ORDER BY id DESC LIMIT 1").fetchone()
            if previous is None or current is None or previous[0] == current[0]:
                print(f"[{now}] 0x3C: nothing to compare against -- this is the "
                      "first configuration reading in this database.")
            else:
                changes = game_config_diff(conn, previous[0], current[0])
                if not changes:
                    # Not nothing: 0x3C covers options this tool cannot read
                    # (bill acceptor settings, attendant menus). Saying so is
                    # better than implying the exception was spurious.
                    note = ("0x3C with no change in any game configuration "
                            "field this tool reads -- the option that changed "
                            "is one LP 0x53/0xB5 does not report")
                    print(f"[{now}] {note}")
                    conn.execute("UPDATE interrogations SET note = ? WHERE id = ?",
                                 (note, current[0]))
                    _safe_commit(conn, now)
                else:
                    detail = "; ".join(
                        f"game {g}: {f} {a!r} -> {b!r}" for g, f, a, b in changes)
                    print(f"[{now}] 0x3C changed: {detail}")
                    conn.execute("UPDATE interrogations SET note = ? WHERE id = ?",
                                 (f"0x3C: {detail}", current[0]))
                    material = [c for c in changes
                                if c[1] in EPOCH_WORTHY_CONFIG_FIELDS]
                    if material:
                        why = "; ".join(
                            f"game {g}: {f} {a!r} -> {b!r}" for g, f, a, b in material)
                        epoch_id = open_epoch(
                            conn, now, "options_changed", state.identity or {},
                            f"operator changed options (0x3C seen {seen_at}): {why}")
                        state.epoch_id = epoch_id
                        print(f"[{now}] EPOCH {epoch_id}: {why}. Meter readings "
                              "either side of this boundary are not comparable "
                              "-- SAS counts credits, so a denomination change "
                              "rescales every figure in the database.")
                    _safe_commit(conn, now)

    # Read ONCE and kept: this same instant closes the sweep and opens the
    # next event-rate window at the reset below, so the window is exactly
    # one cycle period end to end. Reading the clock again down there would
    # also be correct, and would cost a call per cycle for the microseconds
    # of printing in between -- during which nothing polls, so no event can
    # arrive.
    mono_sweep_end = monotonic_fn()
    meter_poll_elapsed = mono_sweep_end - mono_now
    # What this cycle actually put on the wire, not what the flags allow.
    #
    # This used to read ``table_c7_sweep`` -- the flag saying C-7 sweeps are
    # enabled at all -- where it meant ``c7_due``, the decision this cycle
    # made. With --table-c7-interval 300 that is wrong on 149 cycles out of
    # every 150: the label read "22polls" for a cycle that had made 9, and
    # the over-count landed in the one message a human reads when deciding
    # whether the sweep is too heavy. A 2.4x exaggeration there argues for
    # cutting a sweep that was never the problem.
    #
    # AND THE SAME MISTAKE RECURRED on 2026-11-08 with drain priority: the
    # line read "60lp" for a cycle that made 8, because `draining` was
    # missing from every term below while the call site had it. 8 long
    # polls plus 8 heartbeats at the 0.3 s floor is 4.8 s, and the cycle
    # took 4.796 s -- the arithmetic was the only thing that said so. The
    # rule this keeps failing: **this count must be computed from the same
    # expressions the call site uses, never from the flags they are
    # derived from.**
    # AND A THIRD TIME, 2026-11-13, by me. --full-meter-interval and
    # --validation-meters-interval gave those two sweeps a cadence; the
    # call site moved to `full_due` and `validation_due` and this count
    # did not. 8 + 1 + 39 + 12 = 60, so every cadenced cycle reported
    # "60lp" while making 9. The operator read it as the intervals not
    # working -- "Is still don't see any c7" -- and so did I, and I spent
    # two rounds diagnosing a sweep that was behaving perfectly.
    #
    # The rule above is right and is now enforced by a test that counts
    # the client's actual calls and compares them with this number, which
    # is the only form of the rule that cannot be broken by the next
    # person to add a term.
    # AND A FOURTH TIME, 2026-11-29, in a way the rule above does not
    # cover. Every term DID match the call site's expression. But a sweep
    # the call site started can be ABANDONED MID-FLIGHT by the drain
    # probe, and no flag evaluated before it knows that. Asset 246,
    # 01:05:55: reported `79lp+11gp` in 5.056s, where the same sweep
    # completed at 01:16:01 reported `79lp+97gp` in 46.4s. Eleven general
    # polls is not eleven-ninety-sevenths of a heartbeat cadence -- that
    # sweep made about a tenth of its long polls and claimed all of them.
    #
    # The operator could not tell an abandoned sweep from a fast one and
    # neither could I; the diagnosis came from differencing the GENERAL
    # poll count, which is measured.
    #
    # SO STOP PREDICTING IT. Every client call in _poll_all_meters() goes
    # through its one poll() helper, which now counts them. The number is
    # what the sweep did, and the whole class of mistake this comment
    # records -- four occurrences, three of them costing a diagnosis --
    # cannot recur, because there is nothing left to derive.
    meter_poll_count = polls_made[0]
    # The heartbeats are general polls, and §2.3.3 counts general polls and
    # long polls against ONE budget. Reporting them separately keeps both
    # facts visible: how much work the sweep is, and how much of the 200 ms
    # floor the whole cycle consumes.
    heartbeat_count = heartbeat.count
    # THE COST, ON EVERY CYCLE LINE, because a knob whose price is invisible
    # gets left on. `supp` is the headline: heartbeats that found the queue
    # NOT empty, where the sampler stood down. A burst drives it to the whole
    # count, which is the design working.
    if credit_sampler is None:
        credit_note = ""
    else:
        due = credit_sampler.beats // max(1, credit_poll_every)
        supp = due - (credit_sampler.taken + credit_sampler.preempted
                      + credit_sampler.failed)
        credit_note = (f" credits={credit_sampler.taken}"
                       f"/{credit_sampler.beats}gp")
        if credit_sampler.preempted:
            credit_note += f" preempted={credit_sampler.preempted}"
        if credit_sampler.failed:
            credit_note += f" failed={credit_sampler.failed}"
        if supp > 0:
            credit_note += f" stood-down={supp}"
    # Decide which epoch these readings belong to BEFORE writing them, so a
    # clear or a swap never lands rows in the epoch it ended.
    #
    # Both exception dispatchers run above this, so an announcement seen in
    # this cycle's general poll or drained by a heartbeat mid-sweep is acted
    # on here, with this cycle's meters. When the announcement arrives DURING
    # the sweep those meters are a mix of before and after, which no ordering
    # can fix -- so they go to the new epoch, because under-crediting the old
    # history is recoverable and contaminating it is not. burst_remaining is
    # raised at the same time, so the next, unambiguous cycle is sampled
    # immediately rather than at the usual history interval.
    try:
        maintain_epoch(conn, client, state, values, now)
        # AFTER the epoch bookkeeping, because that is what refreshes
        # state.identity, and inside the same guard: a rename is cosmetic
        # and must never be the reason a gateway stops logging.
        note_hostname(state, now)
    except Exception as e:  # noqa: BLE001
        # Continuity bookkeeping must never be the reason a gateway stops
        # logging. A missed epoch boundary is recoverable at the CMS; a poller
        # that died on a floor at 3am is not.
        print(f"[{now}] WARNING: epoch bookkeeping failed ({type(e).__name__}: "
              f"{e}); continuing to log into epoch {state.epoch_id}.",
              file=sys.stderr)

    columns = ", ".join(ALL_METER_FIELDS)
    qmarks = ", ".join("?" for _ in ALL_METER_FIELDS)
    bind = tuple(values[f] for f in ALL_METER_FIELDS)

    conn.execute(
        f"INSERT OR REPLACE INTO meters_current (id, polled_at, epoch_id, {columns}) "
        f"VALUES (1, ?, ?, {qmarks})",
        (now, state.epoch_id, *bind),
    )

    # PLAY SESSIONS, only when asked for, and HERE on
    # purpose: `values` is the reading this cycle already took for the
    # write above, so a session boundary and the meter row can never
    # disagree by a spin. That is Fable's caution 2 made structural
    # rather than remembered -- there is one reading, passed to both.
    #
    # It polls NOTHING. Operator, 2026-12-01: "Snapshots for c7 will be
    # the last polled values, we won't poll again... to not to jeopardize
    # ticket in, ticket out and other essential movements." A cycle
    # carrying a full C-7 sweep measured 16.8 s and SAS 15.7 gives a
    # system validation request ten seconds, so an on-demand sweep at a
    # boundary would cause the very handpay this gateway exists to stop.
    if play_params is not None:
        import play_sessions
        for line in play_sessions.on_cycle(
                conn, values=values, now=now, params=play_params,
                epoch_id=state.epoch_id, mono=monotonic_fn(),
                out_of_service=state.attendant_out_of_service):
            print(f"[{now}] {line}")

    decreased = state.last_meters is not None and any(
        values[f] is not None and state.last_meters.get(f) is not None and values[f] < state.last_meters[f]
        for f in DECREASE_CHECK_FIELDS
    )
    if decreased or anomaly:
        state.burst_remaining = history.burst_count

    # THE CADENCE IS NOW INDEPENDENT OF THE MODE (2026-11-19). It used to
    # read `if mode == "append": write_history = True`, so append wrote a row
    # every cycle and `interval` was documented as ring-only. The operator
    # needs append ON THE FLOOR -- "200 rows is nothing, we'll need the meter
    # history for disaster recovery" -- without a row every two seconds, so
    # the two ideas are separated: MODE decides whether old rows are ever
    # evicted, INTERVAL decides how often a row is written. Append with
    # interval 0 is the old behaviour exactly, and is still what the lab runs.
    #
    # THE BURST STAYS ABOVE THE INTERVAL, and that is what makes a long
    # interval safe. `decreased` is computed every cycle from the in-memory
    # last_meters, not from this table, so a RAM clear or a rollover is
    # detected at full poll resolution however rarely history is written --
    # and when it is, the next burst_count polls are written regardless of
    # the interval. A thirty-minute cadence therefore costs resolution only
    # across stretches where nothing happened.
    if state.burst_remaining > 0:
        write_history = True
        state.burst_remaining -= 1
    else:
        write_history = (
            state.last_history_write is None
            or history.interval <= 0
            or (mono_now - state.last_history_write) >= history.interval
        )

    if write_history:
        conn.execute(
            f"INSERT INTO meters_history (polled_at, epoch_id, {columns}) "
            f"VALUES (?, ?, {qmarks})",
            (now, state.epoch_id, *bind),
        )
        state.last_history_write = mono_now
        if history.mode == "ring" and history.cap:
            # NEVER EVICT A ROW THE SERVER HAS NOT ACKNOWLEDGED.
            #
            # Found by the server side on 2026-11-16: the eviction used to
            # delete the oldest rows BY COUNT, whatever their synced_at. The
            # ring holds history.cap rows at history.interval seconds, which
            # at the defaults is about three hours -- so a link down longer
            # than that silently deleted meter history the server never
            # received. That is the one thing the retention spec says never
            # happens, and the gateway is supposed to be the server's backup
            # of last resort.
            #
            # WHAT THIS COSTS, SAID PLAINLY: during an outage the ring stops
            # evicting and meters_history grows like append mode until the
            # link returns. That is the correct trade -- disk is recoverable
            # and a deleted unacknowledged row is not -- but it does mean
            # ring is a soft cap, not a hard one, and a gateway left offline
            # for weeks grows at the append rate. db_maintain reports the
            # row count; --db-size-warning-mb is the backstop.
            #
            # THE SENTENCE ABOVE WAS A PROMISE THE CODE DID NOT KEEP, until
            # 2026-11-18. There used to be an `else` here: when NO row was
            # acknowledged it fell back to evicting by count, whatever the
            # synced_at. The intent was the bench, where nothing is ever
            # acknowledged -- but an outage DEGENERATES INTO THAT CASE. The
            # statement below deletes the acknowledged rows outside the
            # newest `cap`, and during an outage the newest `cap` rows are
            # all unacknowledged, so every acknowledged row goes, the count
            # of acknowledged rows reaches zero, and the fallback took over
            # and deleted the unacknowledged ones. Simulated at cap=3:
            #
            #   outage cycle 1-3: protected, unacked 1 -> 2 -> 3
            #   outage cycle 4+:  fallback, unacked rows deleted
            #
            # So the protection lasted `cap` cycles -- about three hours at
            # the defaults -- and then did the one thing it existed to
            # prevent. The test that should have caught it ran ONE cycle.
            #
            # The operator chose the promise over the fallback on 2026-11-18
            # ("Grow through an outage"), so there is now one rule and no
            # fallback: AN UNACKNOWLEDGED ROW IS NEVER DELETED HERE. The
            # cost lands on the bench, where nothing is ever acknowledged
            # and the ring therefore never caps at all. That is said out
            # loud at startup rather than left to be discovered.
            conn.execute(
                "DELETE FROM meters_history WHERE synced_at IS NOT NULL "
                "AND id NOT IN (SELECT id FROM meters_history "
                "ORDER BY id DESC LIMIT ?)",
                (history.cap,),
            )

    _safe_commit(conn, now)
    state.last_meters = values

    # Events that arrived in place of a LONG poll's response rather than a
    # general poll's. Section 12.3 allows a machine in real time event mode
    # to pre-empt any long poll reply with an event; the client reissues the
    # long poll and keeps the event instead of discarding it, and this is
    # where those get recorded.
    #
    # Draining EVERY cycle is not optional. The client's pending list has no
    # cap, so a caller that enables RTE and never drains grows it without
    # bound for as long as the run lasts -- which on a multi-hour soak with a
    # ~70-long-poll sweep is the one memory leak this tool could have.
    if rte:
        interleaved = client.drain_rte_events()
        for event in interleaved:
            # event.arrived_at, NOT `now`.
            #
            # These are drained once per cycle, so `now` is the end of the
            # sweep and is IDENTICAL for every event in the batch. Stamping
            # forty-odd events with one time throws away when each landed,
            # and that is the only thing that can distinguish a poller which
            # stalled for a minute from one which was sweeping and
            # collecting the whole time.
            #
            # It is not a cosmetic difference. A queue-safety check read "no
            # event arrived inside this 58-second gap" off cycle-stamped
            # rows and reported six stalls during a soak that was running
            # perfectly -- the absence was guaranteed by the stamping, not
            # by anything the gateway did.
            _dispatch_exception(client, conn, event.arrived_at or now,
                                int(event.code), state=state,
                                source="rte-interleaved",
                                fields=(event.fields or None))
        if interleaved:
            print(f"[{now}] {len(interleaved)} event(s) arrived interleaved with "
                  f"long polls: "
                  f"{', '.join(f'0x{e.code:02X}' for e in interleaved)}")

    # HEADROOM, not occupancy.
    #
    # "42 events per cycle against a queue of 67" was the wrong measure and
    # this project used it for days: §12.3 drains the queue on EVERY message,
    # so a cycle's event count says nothing about depth. What matters is the
    # RATE against what §2.3.3's pacing allows us to collect:
    #
    #     capacity = 1 / min_poll_interval     events per second
    #
    # On 2026-11-06 the operator was at 3.2 events/s against a capacity of
    # 3.3 -- 97% -- and nothing said so. Autoplay alone is 25%; sixty
    # seconds of pressing CHANGE and CASHOUT took it to the ceiling, and the
    # queue built because a stalled long poll is dead air where nothing is
    # collected.
    # Read off the transport rather than taken as an argument: the pacing
    # floor is enforced there, on every write, and a copy passed down here
    # could drift from the one actually in force. The thing being reported
    # must be the thing being obeyed.
    pace = getattr(getattr(client, "transport", None),
                   "_min_poll_interval", 0.0) or 0.0
    capacity = (1.0 / pace) if pace > 0 else 0.0

    # THE PERCENTAGE MUST BE AGAINST THE DIVISOR THE DECISION USES, and for
    # a day it was not. Corrected 2026-11-26 (HANDOVER §15o).
    #
    # `capacity` above is read live off the transport, so while
    # --drain-fast-poll is engaged it is the FAST rate -- 25/s at 40 ms
    # rather than 5/s at 200 ms. But _should_drain() decides against
    # `state.baseline_capacity`, deliberately: §9 records the exit condition
    # being corrected to "leave against the 3.3/s baseline budget rather
    # than the fast-poll-inflated capacity, which was turning the defence
    # off while it was still draining."
    #
    # The logic was fixed there and THIS LINE KEPT THE OLD DIVISOR, so the
    # printed percentage fell as the defence engaged and kept falling the
    # harder it worked. The operator watched a mash on 2026-11-26 and saw
    # `3.20/25.0ev/s=13%` beside a deferred sweep, against an engage
    # threshold of 50%, and reasonably concluded something was broken.
    # Nothing was: 3.20 against the 5.0 baseline is 64%.
    #
    # So report the baseline ratio, and name the fast rate separately when
    # one is in force -- the reader needs both, but only one of them is
    # deciding anything.
    budget = state.baseline_capacity or capacity
    collected = state.events_this_cycle
    # MATCHED WINDOW, not the sweep. See PollState.events_window_mono.
    window = _event_window(state, mono_sweep_end, meter_poll_elapsed)
    rate = (collected / window) if window > 0 else 0.0
    used = (100.0 * rate / budget) if budget else 0.0
    fast = (f" (draining at {capacity:.1f}/s)"
            if capacity > budget + 0.01 else "")
    headroom = f"{rate:.2f}/{budget:.1f}ev/s={used:.0f}%{fast}"
    # What _should_drain() reads on the next cycle. STILL the live capacity:
    # it is the fallback used when baseline_capacity is unset, and storing
    # the baseline here would make that fallback a tautology.
    state.last_event_rate, state.last_capacity = rate, capacity

    # WHAT CAN ACTUALLY BE MEASURED, AND WHAT CANNOT.
    #
    # This line has been wrong twice, in two different ways, and the second
    # is worth keeping written down because it was subtler and it shipped.
    #
    # FIRST: warned when the sweep ran longer than --interval. That is the
    # sleep between cycles and says nothing about whether events survive,
    # so it fired on every full sweep and became background. The operator
    # objected, correctly.
    #
    # SECOND (2026-11-09, mine): warned when the sweep ran longer than
    # `queue_depth / rate`, calling that "the time the queue survives".
    # **The arithmetic does not hold.** `rate` is events_this_cycle /
    # elapsed -- the rate this poller COLLECTED events. A collected event
    # is not in the queue. So it divided the queue depth by the rate the
    # queue is being EMPTIED and called the answer a time-to-overflow. It
    # fired at 00:41:43 on a cycle collecting 1.66 events/s while making
    # 102 general polls in 59.7s -- draining 1.71/s, slightly faster than
    # it collected, with the queue stable and nothing lost.
    #
    # THE ARRIVAL RATE IS NOT OBSERVABLE. A host sees what it collected and
    # what the cabinet reports losing. It never sees what the cabinet
    # produced. Any warning resting on arrival rate rests on a number we
    # do not have, however reasonable the formula looks.
    #
    # So this warns on the two things that ARE measured: evidence of loss
    # that already happened, and saturation of the poll budget (the EVENT
    # HEADROOM line below, which was right all along).
    lost_now = state.overflows_this_cycle + state.gaps_this_cycle
    if lost_now:
        print(
            f"[{now}] WARNING: EVENTS WERE LOST IN THIS CYCLE — "
            f"{state.overflows_this_cycle} buffer overflow(s) reported by "
            f"the cabinet, {state.gaps_this_cycle} stream gap(s) from "
            f"§12.5.3's own arithmetic. The sweep took "
            f"{meter_poll_elapsed:.1f}s across {meter_poll_count} long "
            f"polls and {heartbeat_count} general polls, collecting "
            f"{rate:.2f} of a {budget:.1f}/s budget{fast}. "
            + sweep_remedies(
                drain_priority=drain_priority, was_draining=draining,
                full_meter_sweep=full_meter_sweep,
                full_meter_interval=full_meter_interval,
                validation_meters_sweep=validation_meters_sweep,
                validation_meters_interval=validation_meters_interval,
                table_c7_sweep=table_c7_sweep,
                table_c7_interval=table_c7_interval,
                poll_interval=state.normal_poll_interval,
                drain_fast_poll=drain_fast_poll,
                decline_aft_cashout=state.decline_aft_cashout)
            + f" A larger --interval is NOT the remedy — it is the sleep "
            f"between cycles, and {SAS_MAX_POLL_INTERVAL_S}s is the §2.3.3 "
            "ceiling."
        )
    elif interval is not None and meter_poll_elapsed >= interval:
        # A long sweep that loses nothing is a COST, not a fault: it buys
        # 154 Table C-7 meters and 39 single ones. Said once, quietly.
        print(f"[{now}] note: sweep {meter_poll_elapsed:.1f}s over "
              f"--interval {interval}s, collecting {rate:.2f}/{budget:.1f} "
              f"events/s{fast} with nothing reported lost")

    if used >= 70.0:
        print(f"[{now}] ** EVENT HEADROOM {used:.0f}% -- {rate:.2f} events/s "
              f"against the {budget:.1f}/s baseline §2.3.3 pacing allows us "
              f"to collect{fast}. Above this the queue builds, and a stalled "
              f"long poll is dead air where nothing drains. "
              + sweep_remedies(
                  drain_priority=drain_priority, was_draining=draining,
                  full_meter_sweep=full_meter_sweep,
                  full_meter_interval=full_meter_interval,
                  validation_meters_sweep=validation_meters_sweep,
                  validation_meters_interval=validation_meters_interval,
                  table_c7_sweep=table_c7_sweep,
                  table_c7_interval=table_c7_interval,
                  poll_interval=state.normal_poll_interval,
                  drain_fast_poll=drain_fast_poll,
                  decline_aft_cashout=state.decline_aft_cashout))
    state.events_this_cycle = 0
    state.events_seen_live = 0
    state.preempted_events_live = 0
    state.overflows_this_cycle = 0
    state.gaps_this_cycle = 0
    # THE NUMERATOR'S WINDOW RESTARTS HERE, with the numerator. Everything
    # counted from now until the next reset -- the drain sleep below, the
    # next cycle's top general poll, the next sweep -- is divided by the
    # time since this line. The failure paths above return without
    # resetting, deliberately, and this anchor stays with them.
    state.events_window_mono = mono_sweep_end

    # NAME THE CADENCE, DO NOT JUST CITE IT. "(cadence)" on its own sent the
    # operator to ask what it meant twice -- 2026-11-30 and earlier -- which
    # makes the line the problem, not the reader. The number is right here
    # and costs nothing to print, and "skipped" reads as "a reading was
    # lost" unless the line says otherwise: the meters on this same line
    # ARE this cycle's, only the history ROW was skipped.
    if write_history:
        note = "history written"
    else:
        waited = (0.0 if state.last_history_write is None
                  else mono_now - state.last_history_write)
        note = (f"history row skipped -- meters read, --history-interval is "
                f"{history.interval:g}s and {waited:.0f}s have passed")
    if decreased:
        note += ", meter decrease detected"
    elif anomaly:
        note += ", anomaly signaled"
    restricted_note = _restricted_ticket_note(values)
    print(
        f"[{now}] {headroom} coin_in={values['total_coin_in']} coin_out={values['total_coin_out']} "
        f"games_played={values['games_played']} ticket_in_cashable_cents={values['ticket_in_cashable_cents']} "
        f"ticket_out_cashable_cents={values['ticket_out_cashable_cents']}"
        f"{restricted_note} "
        f"meter_poll={meter_poll_elapsed:.3f}s/{meter_poll_count}lp+{heartbeat_count}gp"
        f"{credit_note} — {note}"
    )


def _sas_poll_interval(value: str) -> float:
    """argparse type= for --interval: SAS 6.02 §2.3.3 ("Polling Rate")
    is explicit that a host "may not" poll a single machine faster than
    once per 200 ms, nor slower than once per 5000 ms — a protocol
    requirement, not a tuning preference. Enforced here rather than
    just documented, because a --interval outside this range doesn't
    fail loudly on its own: it risks the EGM misbehaving (or, on the
    slow side, the machine's own link-down detection tripping) in a way
    that would look like a bug in whatever's being tested against this
    tool, not a misconfigured poll rate.
    """
    parsed = float(value)
    if not SAS_MIN_POLL_INTERVAL_S <= parsed <= SAS_MAX_POLL_INTERVAL_S:
        raise argparse.ArgumentTypeError(
            f"--interval must be between {SAS_MIN_POLL_INTERVAL_S}s and {SAS_MAX_POLL_INTERVAL_S}s "
            f"(SAS 6.02 §2.3.3's own polling-rate bounds for a single machine), got {parsed}s"
        )
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """The command line, built separately so it can be inspected without
    running the poller.

    Split out on 2026-11-10 so a test could format every help string. They
    had been unformattable for a day: a drain-priority f-string produced a
    literal "50%% of", argparse read "%% o" as a conversion and `--help`
    raised TypeError for the whole tool. A help string nobody can print is
    worse than no help string, and nothing could have caught it while the
    parser existed only inside main().
    """
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("config", help="gateway .ini file (see saspy/config.py or MANUAL.md)")
    parser.add_argument("--db", default="gateway.sqlite3", help="SQLite file to write to")
    parser.add_argument(
        "--interval",
        type=_sas_poll_interval,
        default=SAS_MAX_POLL_INTERVAL_S,
        help=f"seconds between poll cycles ({SAS_MIN_POLL_INTERVAL_S}-{SAS_MAX_POLL_INTERVAL_S}, "
        "SAS 6.02 §2.3.3's own bounds for polling a single machine)",
    )
    parser.add_argument("--cycles", type=int, default=0, help="stop after N cycles (default: run until Ctrl-C)")
    parser.add_argument(
        "--mode",
        choices=("ring", "append"),
        default="ring",
        help="'ring' (default): capped meters_history at a decoupled write cadence — the flash-safe default. "
        "'append': unbounded meters_history written every cycle — the original lab/stress-testing behavior. "
        "Ticket tables are always deduplicated, not capped — see the module docstring.",
    )
    parser.add_argument(
        "--history-cap",
        type=int,
        default=DEFAULT_HISTORY_CAP,
        help="max rows kept in meters_history in ring mode (default: %(default)s); ignored in append mode",
    )
    parser.add_argument(
        "--history-interval",
        type=float,
        default=None,
        help="minimum seconds between meters_history writes, outside a burst, "
        f"in BOTH modes. Unset it defaults to {DEFAULT_HISTORY_INTERVAL:g}s in "
        "ring mode and to every cycle in append mode, which is what each did "
        "before this applied to append. 0 means every cycle. A burst -- a "
        "meter decrease, a failed poll, an anomaly -- overrides it, so a long "
        "interval costs resolution only where nothing happened",
    )
    parser.add_argument(
        "--burst-count",
        type=int,
        default=DEFAULT_BURST_COUNT,
        help="consecutive polls logged at full resolution after a meter decrease or failed poll "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--skip-ticket-out-backfill",
        action="store_true",
        help="skip the one-time startup read of the full ticket-out buffer (indices 1-31)",
    )
    parser.add_argument(
        "--seed-validation-pool",
        type=int,
        default=0,
        metavar="N",
        help="top up validation_pool to at least N 'available' rows with random test numbers "
        "(default: 0, don't seed — hand-insert real numbers yourself if you have them)",
    )
    parser.add_argument(
        "--db-size-warning-mb",
        type=int,
        default=0,
        metavar="MB",
        help="print a warning every cycle the database file is at or above this size, as an early "
        "signal before a full partition actually fails a write (default: 0, disabled)",
    )
    parser.add_argument(
        "--skip-full-meter-sweep",
        action="store_true",
        help=f"skip the ~{len(SINGLE_METER_COLUMNS)} individual single-meter long polls each cycle "
        "(sm_* columns are left NULL) — lighter per-cycle wire traffic, for hardware where that "
        "much extra polling isn't affordable. The six core meters, eight ticket meters, and the "
        "other grouped meter polls (LP 0x18/0x19/0x1C/0x1E/0x2D/0x4F) still run either way.",
    )
    parser.add_argument(
        "--skip-table-c7-sweep",
        action="store_true",
        help=f"skip the {len(TABLE_C7_EXTENDED_COLUMNS)} extra meters read via LP 0x6F in "
        f"{TABLE_C7_CHUNK_COUNT} chunked exchanges (c7_* columns are left NULL) — nearly the rest "
        "of Table C-7 beyond the core/ticket meters (per-denomination bill counts, AFT transfer "
        "meters, SAS-validation-specific meters, and more). Independent of "
        "--skip-full-meter-sweep: this poll is far more wire-efficient per meter (12 meters per "
        "exchange, self-describing size) than the single-meter sweep, so it's worth keeping on "
        "even where that one isn't affordable.",
    )
    parser.add_argument(
        "--table-c7-interval",
        type=float,
        default=DEFAULT_TABLE_C7_INTERVAL,
        metavar="SECONDS",
        help=f"how often to run the Table C-7 sweep (default {DEFAULT_TABLE_C7_INTERVAL:.0f}s; "
        "0 = every cycle). C-7's extended meters are cumulative lifetime counters, so a "
        "cadence costs nothing in resolution and keeps the cycle inside its interval. "
        "Ignored when --skip-table-c7-sweep is given",
    )
    parser.add_argument(
        "--no-drain-priority",
        dest="drain_priority",
        action="store_false",
        help="turn OFF the deferral of optional meter sweeps under load. "
             "Only for measuring what the deferral is worth, by running a "
             "window without it. A floor gateway should not use this.",
    )
    parser.add_argument(
        "--drain-priority",
        dest="drain_priority",
        action="store_true",
        default=True,
        help="when the cabinet produces events faster than the sweep leaves "
             # argparse runs help through %-formatting, so every literal
             # percent sign must be doubled -- including the ones an
             # f-string computes. ".0%" produces a bare "%", which argparse
             # then read as a conversion: "50% of" parsed as "% o" and
             # raised "%o format: an integer is required, not dict". That
             # broke --help for the WHOLE tool, not just this flag, from
             # 2026-11-09 until it was found on 2026-11-10.
             f"room to collect ({DRAIN_ENTER_FRACTION * 100:.0f}%% of the "
             f"§2.3.3 budget), defer the optional meter sweeps and spend "
             f"the time on general polls instead; resume below "
             f"{DRAIN_LEAVE_FRACTION * 100:.0f}%%. Coin in, coin out and games "
             "played are still read every cycle -- only the 39 single "
             "meters, 13 Table C-7 chunks and 12 validation polls are "
             "deferred, and those are cumulative so nothing is lost by "
             "reading them later. The ticket validation pool is never "
             "deferred either way. One sweep per burst drops out "
             "mid-group as well, purely so --drain-fast-poll can engage "
             "without waiting for it (operator, 2026-12-05). Measured on "
             "2026-11-08: a button burst "
             "put 43%% of poll slots into long polls that drain nothing, "
             "collecting 1.6 events/s against a 3.3/s budget while the "
             "cabinet produced 11.5/s. **ON BY DEFAULT since 2026-11-11**, "
             "at the operator's instruction: \"drain priority must be on by "
             "default, not only during soak. It really helps losing less of "
             "rte.\" Kept as an explicit flag so a unit file can say so out "
             "loud; --no-drain-priority turns it off",
    )
    parser.add_argument(
        "--drain-fast-poll",
        action="store_true",
        help="while --drain-priority is ON, poll at the machine's "
             f"advertised {SAS_FAST_POLL_INTERVAL_S*1000:.0f} ms rate "
             "instead of --min-poll-interval, and go back the moment it "
             "ends. §12.2 allows the rate to be increased under real time "
             "events; Table 7.14e bit 0 is where the machine says it "
             "supports it, and a machine that has not said so is never "
             "polled fast. One poll drains one event, so this raises the "
             "drain ceiling from 3.3/s to 25/s — above the 11.5/s a button "
             "burst produced on the lab cabinet. Requires --drain-priority. "
             "OFF by default: it changes what goes on the wire",
    )
    parser.add_argument(
        "--drain-burst-preemptions",
        type=int,
        default=DRAIN_BURST_PREEMPTIONS,
        metavar="N",
        help="how many times ONE long poll may be pre-empted before the "
             "meter sweep gives up and lets drain priority engage "
             f"(default {DRAIN_BURST_PREEMPTIONS}). The rate probe cannot "
             "answer this: it has a 5-second floor, because one event in "
             "the first 50 ms reads as 20/s. A burst arriving at the TOP "
             "of a sweep is inside that floor. This is a COUNT, not a "
             "rate, so it needs no floor. Set it ABOVE one spin's worth "
             "of events -- a game start, its reel stops, a game end and "
             "the lamp toggles, a mean of 7.1 on the lab cabinet -- or "
             "drain priority engages on ordinary play and starves the "
             "Table C-7 sweep. Set it below 24, which is only max_requeue "
             "doing duty as a burst detector",
    )
    parser.add_argument(
        "--drain-fast-poll-interval",
        type=float,
        default=SAS_FAST_POLL_INTERVAL_S,
        metavar="SECONDS",
        help=f"the rate --drain-fast-poll uses (default "
             f"{SAS_FAST_POLL_INTERVAL_S}). Clamped at "
             f"{SAS_FAST_POLL_INTERVAL_S} — §12.2 names that number, and "
             "this project has polled below it once and recorded it as a bug",
    )
    parser.add_argument(
        "--drain-fast-poll-fallback",
        type=float,
        default=0.10,
        metavar="SECONDS",
        help="the rate to use while draining on a machine that has NOT "
             "advertised Table 7.14e bit 0 (default 0.10). §4.4 lets a "
             "machine ignore a long poll it does not implement, so silence "
             "is not a refusal — it is no answer. 0 disables the fallback "
             "and such a machine stays at --min-poll-interval",
    )
    parser.add_argument(
        "--skip-validation-meters-sweep",
        action="store_true",
        help=f"skip the {len(VALIDATION_METER_TYPES)} LP 0x50 exchanges, one per validation type "
        "(lp50_* columns are left NULL). These are explicitly redundant with the Table C-7 "
        "validation meters (codes 0x80+) that --skip-table-c7-sweep already covers -- deliberate "
        "cross-check, not waste, but LP 0x50 has no batching (unlike LP 6F), so it's the priciest "
        "of the three sweeps per meter actually obtained.",
    )
    parser.add_argument(
        "--skip-last-accepted-bill-poll",
        action="store_true",
        help="skip LP 0x48 (lp48_* columns are left NULL). Its own flag, not "
        "--skip-full-meter-sweep's: unlike every other meter poll here, §7.11 explicitly warns "
        "some older gaming machines don't support LP 0x48 at all, and that failure is a genuine "
        "SASError on the whole exchange (not a soft per-field skip like LP 0x6F's), which would "
        "otherwise abort every cycle's row write on such a machine.",
    )
    parser.add_argument(
        "--server-ticket-authority",
        action="store_true",
        help="THE FLOOR PATH for ticket-in (spec §9). On exception 0x67 the "
        "poller writes the escrowed ticket's validation number to the "
        "validation_queries table; the gateway client (python3 -m "
        "gateway.client, a separate process) sends it to the server as "
        "VALIDATION_QUERY and writes the server's answer back; the poller then "
        "tells the machine exactly that with LP 0x71. The gateway decides "
        "nothing: not validity, not the amount, not even for a ticket it "
        "printed itself. With no client running, or no server answering, every "
        "ticket is refused with 0x80 after --ticket-query-timeout and handed "
        "back. Cannot be combined with --lab-ticket-authority.",
    )
    parser.add_argument(
        "--ticket-query-timeout",
        type=float, default=2.0, metavar="SECONDS",
        help="how long the poll loop waits for the server's answer to one "
        "ticket before refusing it locally (default %(default)s; spec §15 "
        "QUERY_TIMEOUT is 'pending lab'). Nothing else is polled during the "
        "wait, so this must stay well inside §2.3.3's 5 s ceiling.",
    )
    parser.add_argument(
        "--ticket-query-backoff",
        type=float, default=30.0, metavar="SECONDS",
        help="after an unanswered query, refuse tickets locally WITHOUT asking "
        "for this long (default %(default)s; spec §9.2, QUERY_BACKOFF_WINDOW "
        "'pending lab'). Stops customer reinsertion amplifying a slow server.",
    )
    parser.add_argument(
        "--decline-aft-cashout",
        action="store_true",
        help="answer §8.7's AFT host-cashout request (0x6A/0x6B) with an "
        "all-zeros LP 0x72, which the spec defines as 'cash out by whatever "
        "other means are available'. MOVES NO MONEY -- every amount is zero, "
        "so it is a decline, not a transfer. Measured on this cabinet: "
        "cashout is a three-stage ladder and stage 1 burns ~8s before the "
        "ticket path is even tried, on every cashout, with a full validation "
        "pool. Declining skips it. OFF BY DEFAULT and PER-MODEL: on a "
        "cabinet with no printer 'other means' is an attendant, so there "
        "this makes a handpay arrive sooner rather than a ticket.")
    parser.add_argument(
        "--min-poll-interval",
        type=float,
        default=0.2,
        metavar="SECONDS",
        help="§2.3.3's floor, enforced between EVERY message to the machine -- "
        "general polls and long polls together, since the specification counts "
        "them against one budget: 'The host may not issue general polls or long "
        "polls to any single gaming machine at a rate faster than once per 200 "
        "ms.' (default: %(default)s). §12.2 permits 40 ms while real time events "
        "are enabled, which is a permission and not a target: §12.3 delivers at "
        "most ONE event per poll, so 200 ms already allows five a second against "
        "a measured play rate near 0.85. Raising it is the interesting direction "
        "-- the ceiling is 5000 ms and the general poll must stay inside it, so "
        "this times (--heartbeat-every + 1) has to remain under 5 s. 0 disables "
        "pacing and is for simulated ports only.",
    )
    parser.add_argument(
        "--serve-host-requests",
        action="store_true",
        help="serve inbound WfA pulls from the host_requests table. A server "
        "INSERTs a row naming a validation number and polls it for an "
        "answer; the poller services it at a poll-slot boundary, which is "
        "where the scheduling rule puts it -- an on-demand pull takes the "
        "NEXT slot and never interrupts an in-flight poll. Most requests "
        "are answered from ticket_out_history at zero poll cost; only a "
        "ticket this gateway never saw print falls back to walking LP 0x4D, "
        "and that walk is capped per visit, stops at the request's "
        "deadline, and records what it spent. Off by default: it is the "
        "only inbound command channel this gateway has, and a gateway "
        "nobody is asking should not be listening.",
    )
    parser.add_argument(
        "--no-play-sessions",
        dest="play_sessions",
        action="store_false",
        help="turn OFF play sessions and the money ledger. Here so a "
             "cabinet can be taken out of session recording without "
             "editing the unit file, and for measuring what the "
             "bookkeeping costs by running a window without it. A floor "
             "gateway should not use this.",
    )
    parser.add_argument(
        "--play-sessions",
        dest="play_sessions",
        action="store_true",
        default=True,
        help="record play sessions and a money ledger. "
        "DEFAULT ON since 2026-12-03, on the operator's instruction "
        "'Let's enable play sessions by default'. It was off until then, "
        "because when he agreed the design his condition was that the "
        "poller is working in harmony and 'session is something that we "
        "want to keep as accurate as possible without sacrificing any "
        "other components' -- so it stayed off until he asked. "
        "A session boundary reads the meter values THIS CYCLE ALREADY "
        "HAS: it never polls, so it cannot delay a ticket or a cashout. "
        "S-16 opens a session on MONEY IN and on nothing else -- never "
        "on standing credit and never on a game played. The rules need a "
        "CREDIT BALANCE to close one (S-01 at zero, S-02's choice between "
        "its two timers), and they take it from C-7's own gauge in the "
        "snapshot the cycle already holds, so --credit-poll-every is NOT "
        "required: it only supplies a fresher reading of the same meter. "
        "The money is unaffected regardless, because a ledger row is "
        "machine-level and is written whether or not a session exists. "
        "The two tables drain by themselves -- the client finds every "
        "table with an id and a synced_at -- and sort AFTER the ticket "
        "and handpay priority list, so the drain priority is untouched. "
        "Retention gives them the 30-day default window, because that "
        "policy names only the one big table and fails toward keeping.",
    )
    parser.add_argument(
        "--credit-poll-every",
        type=int,
        default=0,
        metavar="N",
        help="read the current-credits meter (LP 0x1A) every N heartbeats, "
        "ON AN EMPTY QUEUE ONLY (default: 0, off). This feeds detector 7 in "
        "rte_reconcile.py -- the credit ledger, credits before minus wagers "
        "plus wins equals credits after -- which is the only check that "
        "scores an individual game END. Its resolution is set by how often "
        "the gauge is read: once per cycle today, about 25 games, which is "
        "coarser than a one-game fault. "
        "THE COST IS BOUNDED BY CONSTRUCTION, not by this number. The poll "
        "is issued only in the moment a heartbeat has just drained the queue "
        "to EMPTY, so there was no event for that slot to carry. Under a "
        "button burst the queue is never empty, the heartbeat hits its drain "
        "cap instead, and the sampler does not run at all -- it gets out of "
        "the way exactly when event collection matters most, and resumes by "
        "itself afterwards. Try 8 on a cabinet playing 1,500 games/hour: "
        "that is roughly one reading every few seconds against a game every "
        "2.4s. Measure before trusting it; this project has been wrong about "
        "polling cost from first principles before.",
    )
    parser.add_argument(
        "--heartbeat-every",
        type=int,
        default=8,
        metavar="N",
        help="drain the exception queue with a general poll every N long-poll "
        "exchanges during the meter sweep (default: 8). SAS delivers ONE "
        "exception per general poll, so this sets the drain rate, and the "
        "queue overflows when a machine produces exceptions faster than it. "
        "During active play each game is at least two (0x7E started, 0x7F "
        "ended), so a player spinning every two seconds needs better than one "
        "drain per second just to keep level: a 60-exchange sweep at the "
        "default drains eight times in roughly five seconds, which is thin, "
        "and a 73-exchange sweep with the Table C-7 sweep on is thinner. Lower "
        "it to 2 or 3 on a machine that is being played; 0x70 (exception "
        "buffer overflow) in machine_events is the symptom that it is too high.",
    )
    parser.add_argument(
        "--general-poll-retries",
        type=int,
        default=DEFAULT_GENERAL_POLL_RETRIES,
        metavar="N",
        help="consecutive immediate re-poll attempts on a failed general poll, before waiting for the "
        "next --interval cycle (default: %(default)s). A queued SAS exception can be silently "
        "overwritten by the next one before it's ever read if the host doesn't drain fast enough "
        "(Decisions Annex D-09) — this re-polls right away rather than losing that cycle. N=1 disables retrying.",
    )
    parser.add_argument(
        "--allow-server-aft",
        action="store_true",
        help="let the SERVER move money onto this machine (AFT_TRANSFER, "
        "§8.3). OFF BY DEFAULT, and the default is the point: the standing "
        "posture for this gateway is read-only to the EGM, and reversing "
        "that should be something somebody typed for this cabinet rather "
        "than something a server can decide. Needs --serve-host-requests, "
        "which is the channel the push arrives on. The run's existing AFT "
        "caps still apply -- same maximum pushes, same total, same minimum "
        "interval the removed lab auto-credit used -- because a bug on the far end of "
        "a socket is no less likely than one here. A refusal is recorded in "
        "the host_requests row and reaches the server, so a push that was "
        "declined never looks like one that silently vanished.",
    )
    parser.add_argument(
        "--full-meter-interval",
        type=float,
        default=DEFAULT_FULL_METER_INTERVAL,
        metavar="SECONDS",
        help="run the ~39-poll single-meter sweep at most this often "
        "instead of every cycle (default %(default)s = every cycle, which "
        "is what this did before the flag existed). THE DEAREST SWEEP PER "
        "METER: 39 polls for 39 meters, against Table C-7's 13 polls for "
        "154 -- and C-7 already fetches nearly all of the same meters, "
        "coin in, coin out, drop, jackpot, games played and the "
        "per-denomination bill counts among them. So this sweep is the "
        "FALLBACK, not the primary, and 1800 is the sensible floor "
        "setting. Forced back to every cycle if --c7-probation-minutes "
        "finds this cabinet does not answer Table C-7: C-7 is the cheap "
        "source, not the only one, and these 39 polls are what is left "
        "without it.",
    )
    parser.add_argument(
        "--validation-meters-interval",
        type=float,
        default=DEFAULT_VALIDATION_METERS_INTERVAL,
        metavar="SECONDS",
        help="the same, for the 12-poll LP 0x50 validation-meter sweep "
        "(default %(default)s = every cycle). Subject to the same "
        "interlock.",
    )
    parser.add_argument(
        "--no-disable-gaming-until-c7-verdict",
        dest="disable_gaming_until_c7_verdict",
        action="store_false",
        help="do NOT lock a cabinet out of play while the Table C-7 "
             "question is open. The gateway then uses the LP 0x2F fallback "
             "and waits for a quiet cycle to coincide with a full sweep, "
             "which on a played cabinet can be days. For measuring what the "
             "lockout is worth, not for a floor gateway.",
    )
    parser.add_argument(
        "--disable-gaming-until-c7-verdict",
        dest="disable_gaming_until_c7_verdict",
        action="store_true",
        default=True,
        help="ON BY DEFAULT since 2026-11-30. "
             "On a NEW EPOCH -- a new cabinet, a RAM clear, a machine "
        "change -- lock the cabinet out of play (LP 0x01) until the Table "
        "C-7 question is answered, then give play back (LP 0x02). The gate "
        "is a DECIDED question, not a positive answer: C-7 verified, C-7 "
        "distrusted and no C-7 at all are all answers, so a cabinet that "
        "does not implement LP 0x6F is not left disabled. Per SAS 6.02 "
        "§7.4.1 a disabled machine still allows CASH-OUT and "
        "change/attendant, and an active one finishes its current game "
        "first, so no player's credits are trapped. Never fires on an "
        "ordinary comms-restored interrogation. "
        #
        # THE DEFAULT FLIPPED ON 2026-11-30, AND THE OLD TEXT SAID THE
        # OPPOSITE: "Off by default: remotely disabling a gaming machine is
        # opted into, never inherited."
        #
        # Operator: "c7 verdict is important, it must be on all the
        # gateways and default on" -- said after watching GW-002 run for
        # half an hour on a cabinet whose C-7 has been proven eleven times,
        # reaching no verdict at all because the flag was absent from a
        # freshly written gateway.ini and the quiet cycle never came.
        #
        # The old default was a real principle and it is not being
        # discarded lightly. What changed is that every argument for it has
        # been answered by measurement:
        #
        #   a verified cabinet is now dark for 0.8s, not 47s (§18l);
        #   §7.4.1 leaves cash-out and change/attendant working throughout;
        #   the bound is 120s and release_orphaned_lockout() clears a
        #     lockout left by a process that died holding one;
        #   the teardown gives play back on SIGTERM;
        #   and since this morning the gate refuses to fire at all on a
        #     cabinet that has not answered a long poll, so an LP 0x01 is
        #     never sent into silence.
        #
        # Against that: a gateway WITHOUT the gate reaches no verdict on a
        # played cabinet, runs the LP 0x2F fallback for ever, and reads the
        # money through a source nothing has cross-checked. That is the
        # failure this project exists to remove, and it was the default.
        "ON by default: a gateway that cannot answer the C-7 question is "
        "reading money through an unchecked source, which is worse than a "
        "cabinet that is briefly unplayable. --no-disable-gaming-until-"
        "c7-verdict turns it off.",
    )
    parser.add_argument(
        "--c7-verdict-timeout-seconds",
        type=float,
        default=C7_VERDICT_DISABLE_TIMEOUT_S,
        metavar="SECONDS",
        help="the hard bound on that lockout (default %(default)s). When it "
        "expires play is given back WITH the question still open, and the "
        "fact is recorded in poll_errors. A machine left disabled because "
        "a gateway died is worse than one running on the LP 0x2F "
        "fallback: every meter is read either way.",
    )
    parser.add_argument(
        "--c7-probation-minutes",
        type=float,
        default=DEFAULT_C7_PROBATION_MINUTES,
        metavar="MINUTES",
        help="how long to spend deciding whether this cabinet answers "
        "Table C-7 at all (default %(default)s; 0 disables the check and "
        "leaves the sweep on). A cabinet that does not implement LP 0x6F "
        "does not refuse it -- §4.4 lets it say nothing -- so each of the "
        "13 chunks costs a full timeout, and §2.2.1's exception queue does "
        "not survive that every cycle. The decision comes early, after "
        f"{C7_EMPTY_SWEEPS_BEFORE_GIVING_UP} consecutive sweeps answering "
        "zero codes, rather than waiting out the window. A sweep that "
        "answers SOME codes is healthy: the lab cabinet answers 125 of 162 "
        "and §7.21b makes the other 37 a legitimate absence.",
    )
    parser.add_argument(
        "--pool-depth-alert",
        type=int,
        default=DEFAULT_POOL_DEPTH_ALERT,
        metavar="N",
        help="FLOOR under the low-water mark for validation_pool. The live "
        "mark is max(N, 20%% of the pool size at the last recorded fill), so "
        "it scales with the pool instead of alerting at 25-of-200 and "
        "25-of-30 alike; N only binds for pools under 50. While available "
        "numbers are below it, print an active, repeated alert (and log one "
        "PoolLow row per episode) with the 24-hour consumption rate and a "
        "projection of how long is left (default: %(default)s). With no fill "
        "recorded on the database the mark falls back to N, and the alert "
        "says so rather than quoting a percentage of a size nobody knows. "
        "DIFFERENT QUESTION FROM "
        "--pool-age-alert-hours: that one asks whether a top-up is reaching "
        "this gateway, this one asks whether there will be a number for the "
        "next cashout. A pool can be old and full, or young and nearly "
        "empty. At zero every cashout becomes a handpay whatever the "
        "printer limit says, and if the top-up stops it happens on every "
        "gateway at once. 0 disables it.",
    )
    parser.add_argument(
        "--pool-age-alert-hours",
        type=float,
        default=DEFAULT_POOL_AGE_ALERT_HOURS,
        metavar="HOURS",
        help="print an active, repeated alert (and log a PoolStale row to poll_errors) every cycle the "
        "oldest available validation_pool number is at or above this age (default: %(default)s, per "
        "Decisions Annex D-16). Age is not an integrity signal and this never blocks dispensing -- "
        "it's a health signal that a top-up isn't reaching this gateway, or the machine isn't dispensing. "
        "0 or negative disables it.",
    )
    parser.add_argument(
        "--comms-gap-seconds",
        type=float,
        default=DEFAULT_COMMS_GAP_SECONDS,
        metavar="SECONDS",
        help="how long the link must be down before a recovery triggers a full "
        f"interrogation (default: %(default)s). NOT a data-loss threshold: by "
        "§2.2.1's arithmetic the exception queue is gone after roughly 8 seconds "
        "of silence on a played machine and no sweep recovers it. This is the "
        "time it takes somebody to unplug a cable, walk to another cabinet and "
        "plug it in -- which is what the interrogation detects. 0 disables it.",
    )
    parser.add_argument(
        "--no-interrogate-on-connect",
        dest="interrogate_on_connect",
        action="store_false",
        help="skip the startup interrogation. It is on by default because the "
        "first connect is the one moment with nothing to lose -- no cycle has "
        "run, so the ~150 long polls cost no exception queue -- and it is what "
        "later reconnects are compared against.",
    )
    parser.add_argument(
        "--rte",
        action="store_true",
        help="enable real time event reporting (LP 0x0E) for the run. Exceptions "
        "then arrive as Table 12.5 event messages carrying DATA -- a game's wager "
        "and win, a bill's denomination, a door's identity -- instead of a bare "
        "code, and the decoded fields are stored as JSON in machine_events."
        "rte_fields. Section 12.3 also lets the machine answer a LONG poll with an "
        "event instead of the reply; those are collected and stored with source "
        "'rte-interleaved' rather than discarded. RTE is turned off again on exit, "
        "including on Ctrl-C; §12 requires machines to power up in the ordinary "
        "mode, so a power cycle also clears it.",
    )
    return parser


# How many times a poller will reopen its own serial port before giving up
# and letting the supervisor restart it. Not unlimited: a loop that never
# ends is a gateway that never tells anyone, which is the one objection to
# reconnecting that survives (MANUAL.md section 4.6).
RECONNECT_MAX_ATTEMPTS = 10
RECONNECT_BACKOFF_S = (1.0, 2.0, 5.0, 10.0, 30.0)



def record_sas_link(conn, state: str, now: str, *, attempt=None,
                    max_attempts=None, detail=None) -> None:
    """Record the serial link's state, but ONLY WHEN IT CHANGES.

    The server learns the link is healthy from the heartbeat, which reads
    this row. Writing it every cycle would double the gateway's steady-state
    write rate for a value that changes perhaps twice a week, on a device
    whose binding constraint is flash endurance -- so a repeat of the same
    state only refreshes updated_at, which is what proves the poller is
    still alive and still of that opinion.

    `since` is kept from the earlier row on a repeat, so the server can say
    "the link has been down for four minutes" rather than "the link was
    down as of a second ago".
    """
    try:
        row = conn.execute(
            "SELECT state, since FROM sas_link_status WHERE one = 1").fetchone()
        since = row[1] if row and row[0] == state else now
        conn.execute(
            "INSERT INTO sas_link_status "
            "(one, state, since, updated_at, attempt, max_attempts, detail, "
            "epoch_id) VALUES (1, ?, ?, ?, ?, ?, ?, "
            "(SELECT id FROM machine_epochs WHERE ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1)) "
            "ON CONFLICT(one) DO UPDATE SET state=excluded.state, "
            "since=excluded.since, updated_at=excluded.updated_at, "
            "attempt=excluded.attempt, max_attempts=excluded.max_attempts, "
            "detail=excluded.detail, epoch_id=excluded.epoch_id",
            (state, since, now, attempt, max_attempts, detail))
        _safe_commit(conn, now)
    except sqlite3.Error:
        # Never let bookkeeping about the link stop the poller using it.
        pass


def reconnect_serial(config_path, args, conn, state, now_fn, attempt: int):
    """Reopen the serial port by RE-READING THE CONFIG FILE. Returns a client.

    WHY RE-READ RATHER THAN REOPEN THE HANDLE. This is the whole reason the
    project refused a reconnect loop for months: a re-enumeration can change
    the device name, and blindly reopening the old name could attach to a
    DIFFERENT cabinet's adapter. Re-reading the config resolves the port by
    name exactly as a supervisor restart would, so the loop is equivalent to
    the restart it replaces rather than a shortcut around it.

    Two further protections, neither of which existed when that decision was
    taken:

      * the caller sets force_identity_check, so the first cycle after a
        reconnect re-reads the cabinet's identity and opens a
        machine_changed epoch if it is not the same machine (operator's
        2026-11-15 rule);
      * the outage is RECORDED, so a cable that keeps falling out shows up
        as a row somebody can count rather than as silence.

    The operator, 2026-11-18, on the remaining objection: these floors do
    not use USB adapters and do not reissue asset numbers, so the
    device-renaming case this guarded against is not their failure mode --
    while a headless gateway with no SSH that will not restart itself is a
    site visit.
    """
    delay = RECONNECT_BACKOFF_S[min(attempt, len(RECONNECT_BACKOFF_S) - 1)]
    now = now_fn()
    record_sas_link(conn, "reconnecting", now, attempt=attempt + 1,
                    max_attempts=RECONNECT_MAX_ATTEMPTS,
                    detail=f"serial port lost; retrying in {delay:.0f}s")
    print(f"[{now}] serial port lost. Reconnect attempt "
          f"{attempt + 1}/{RECONNECT_MAX_ATTEMPTS} in {delay:.0f}s "
          f"(re-reading {config_path}, so the port is resolved by name).")
    try:
        conn.execute(
            "INSERT INTO poll_errors (occurred_at, poll_name, error_type, "
            "message, epoch_id) VALUES (?, ?, ?, ?, ?)",
            (now, "serial_port", "PortLost",
             f"reconnect attempt {attempt + 1}/{RECONNECT_MAX_ATTEMPTS} after {delay:.0f}s",
             current_epoch_id(conn)))
        _safe_commit(conn, now)
    except sqlite3.Error:
        pass  # the database is not the reason to stop trying to come back
    time.sleep(delay)
    client = connect_from_config(config_path, min_poll_interval=args.min_poll_interval)
    record_sas_link(conn, "up", now_fn(), detail="reopened after a port loss")
    state.force_identity_check = True
    state.force_identity_attempts = 0
    print(f"[{now_fn()}] serial port reopened. Identity will be re-read before "
          "anything is attributed to this cabinet.")
    return client



def main() -> int:
    # Line-buffer stdout. Python block-buffers it when it is not a terminal,
    # so under `nohup ... > soak.log` nothing appears until ~8KB has built up
    # -- about four minutes of cycles at ~250 bytes each. A long-running
    # process whose log stays empty for minutes after it starts is
    # indistinguishable from one that failed to start, and the first thing
    # anyone does is tail the log. Costs nothing: one flush per cycle.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass  # not a reconfigurable stream; the log is merely less prompt

    parser = build_parser()
    args = parser.parse_args()

    history = HistoryConfig(
        mode=args.mode,
        cap=args.history_cap,
        interval=args.history_interval,   # None: HistoryConfig resolves it
        burst_count=args.burst_count,
    )
    state = PollState()
    state.decline_aft_cashout = bool(args.decline_aft_cashout)
    if state.decline_aft_cashout:
        print("§8.7 AFT host-cashout requests will be DECLINED with an "
              "all-zeros LP 0x72, so a cashout goes straight to the ticket "
              "path instead of burning ~8s in stage 1. This moves no money.")

    # Checked BEFORE the port is opened. A refusal that first takes /dev/ttyS0
    # cannot even be read while a soak holds it, and an argument that needs no
    # hardware to validate has no business grabbing hardware to be rejected.
    # THE GATE on the two features that let this poller act on money by
    # itself. The lab ticket file is the authorisation, exactly as it is for
    # ticket-in: it binds to one cabinet, it expires, and the run exits
    if args.drain_fast_poll and not args.drain_priority:
        print("--drain-fast-poll does nothing without --drain-priority: it "
              "only changes the rate WHILE draining, and without it nothing "
              "ever drains.", file=sys.stderr)
        return 2
    if args.drain_fast_poll_interval < SAS_FAST_POLL_INTERVAL_S:
        print(f"--drain-fast-poll-interval {args.drain_fast_poll_interval} is "
              f"below §12.2's {SAS_FAST_POLL_INTERVAL_S}s. This project has "
              f"polled below the floor once and recorded it as a bug; it is "
              f"not a knob.", file=sys.stderr)
        return 2
    if args.allow_server_aft and not args.serve_host_requests:
        print("--allow-server-aft without --serve-host-requests does nothing.\n"
              "  host_requests is the channel an AFT_TRANSFER arrives on, and "
              "nothing is listening to it, so a push from the server would sit "
              "unanswered rather than be refused. This is an ERROR and not a "
              "warning because the flag reads as 'the server may move money "
              "onto this cabinet' and would be silently false for the whole "
              "run -- the kind of no-op that costs a lab session before anyone "
              "notices. Add --serve-host-requests, or drop --allow-server-aft.",
              file=sys.stderr)
        return 2
    if args.server_ticket_authority and not (
            0.1 <= args.ticket_query_timeout <= 4.0):
        print(f"--ticket-query-timeout {args.ticket_query_timeout} is outside "
              "0.1-4.0 s. The poll loop waits this long with nothing else "
              "polled, and §2.3.3 lets a machine go at most 5 s between "
              "polls.", file=sys.stderr)
        return 2
    try:
        client = connect_from_config(args.config, min_poll_interval=args.min_poll_interval)
    except SASPortCapabilityError as e:
        # Worth failing loudly at startup rather than logging endless
        # timeouts into the database: the adapter cannot carry SAS's
        # wakeup bit, so no poll will ever succeed on this port.
        print(f"\n{e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - a bad port/config must not print a traceback
        print(f"\nCould not open the serial port from {args.config}: {e}", file=sys.stderr)
        print(
            "\nCheck the port name in the config file, that the adapter is plugged in, "
            "and that nothing else already holds the port (this client opens it "
            "exclusively, so a second poller or poll_test_tool.py will block it).",
            file=sys.stderr,
        )
        return 2
    conn = open_gateway_db(args.db)
    conn.executescript(SCHEMA)
    migrate_c7_verdicts(conn)
    migrate_epoch_columns(conn)
    migrate_rte_framing_escape_columns(conn)
    conn.commit()
    # PLAY SESSIONS AND THE MONEY LEDGER, off unless
    # asked for. The tables are created only when the flag is on, so a
    # gateway that has never been asked for sessions carries no empty
    # tables for the drain to walk and no columns for a reader to wonder
    # about. The module cannot reach the machine -- a test asserts it
    # imports neither saspy nor serial -- so switching this on cannot
    # delay a ticket.
    play_params = None
    if args.play_sessions:
        import play_sessions
        # --rte ARMS the RTE accumulators. Without it they stay NULL on
        # every row, which is the difference between "RTE ran and saw no
        # game" and "nobody was counting" -- and a loyalty figure must
        # never be computed from the second as though it were the first.
        play_sessions.install_schema(conn, ALL_METER_FIELDS,
                                     rte_enabled=bool(args.rte))
        play_params = play_sessions.SessionParams()
        if not args.credit_poll_every:
            print("  --play-sessions is on with --credit-poll-every 0, so "
                  "the LP 0x1A sampler is never read. SESSIONS STILL RUN: "
                  "the balance comes from C-7's own gauge "
                  "(c7_current_credits, the same meter) in the snapshot "
                  "each cycle already holds. The sampler is only a fresher "
                  "reading of it, so set --credit-poll-every if a session "
                  "should close within seconds of the balance emptying "
                  "rather than within one C-7 sweep.", file=sys.stderr)
        if args.table_c7_interval and args.table_c7_interval > 60:
            print(f"  --play-sessions with --table-c7-interval "
                  f"{args.table_c7_interval:g}s: the credit balance the "
                  f"session rules close on is only as fresh as that sweep "
                  f"unless --credit-poll-every is also set. At 0 (every "
                  f"cycle, what both units run) this does not arise.",
                  file=sys.stderr)
    # The port opened, so the link is up. Recorded once here rather than
    # every cycle: the heartbeat pairs this with how stale meters_current is,
    # and the PAIR is what separates "cable out, poller fighting" from
    # "poller gone" -- two states that look identical from meter age alone.
    record_sas_link(conn, "up", utc_now(), detail="port opened at startup")

    print(f"Polling {args.config} every {args.interval}s, writing to {args.db} (mode={args.mode}).")
    if args.mode == "ring":
        print(
            f"  meters_history: capped at {args.history_cap} rows, written every {args.history_interval}s, "
            f"or every cycle for {args.burst_count} poll(s) after a meter decrease or failed poll."
        )
        print("  the ring is a SOFT cap: it only evicts rows the server has "
              "acknowledged, so it grows at the append rate through a server "
              "outage, and on a gateway with no server at all it never caps. "
              "That is deliberate -- disk is recoverable and a deleted "
              "unacknowledged row is not -- and --db-size-warning-mb is the "
              "backstop.")
    else:
        # THE NUMBER IS NOT A LITERAL, because this is the second time it
        # went stale. It said 72 hours and 25 MB from before the retention
        # spec moved meters_history to 720 h on 2026-11-20 (A50) -- and the
        # 72 h that remains in db_maintain belongs to machine_events, not
        # here. Found by Fable on 2026-12-01 because the operator pasted
        # this banner: it is the first thing anyone reads at a restart, and
        # it stated a window out by a factor of ten against the
        # --db-size-warning-mb it tells them to rely on.
        from db_maintain import DEFAULT_RETENTION_HOURS as _RET
        print(f"  meters_history: written every cycle. It DRAINS to the "
              f"server and db_maintain prunes it {_RET:.0f} hours "
              f"({_RET / 24:.0f} days) after the server acknowledges each "
              "row, so the file levels off instead of growing -- on the "
              "order of 250 MB of meter history at the lab's measured rate, "
              "which is why --db-size-warning-mb is set where it is. "
              "Without a server taking the rows, nothing is acknowledged "
              "and nothing is pruned: then it is unbounded, and "
              "--db-size-warning-mb is the backstop.")
    print(
        f"  meters: {len(ALL_METER_FIELDS)} columns per row "
        # EACH SWEEP REPORTS ITS CADENCE, not just whether it is on. Only
        # C-7 did, because only C-7 had one; the other two gained
        # intervals on 2026-11-12 and the banner still said "enabled",
        # so an operator who had just typed --full-meter-interval 1800
        # could not tell from the output whether it had taken effect.
        f"(single-meter sweep {'skipped' if args.skip_full_meter_sweep else ('every cycle' if args.full_meter_interval <= 0 else f'every {args.full_meter_interval:.0f}s')}, "
        f"Table C-7 sweep {'skipped' if args.skip_table_c7_sweep else ('every cycle' if args.table_c7_interval <= 0 else f'every {args.table_c7_interval:.0f}s')}, "
        f"validation meters sweep {'skipped' if args.skip_validation_meters_sweep else ('every cycle' if args.validation_meters_interval <= 0 else f'every {args.validation_meters_interval:.0f}s')}, "
        f"last-accepted-bill poll {'enabled' if not args.skip_last_accepted_bill_poll else 'skipped'})."
    )
    if args.c7_probation_minutes > 0 and not args.skip_table_c7_sweep:
        print(f"  Table C-7 is on probation: if this cabinet answers zero "
              f"extended meters for {C7_EMPTY_SWEEPS_BEFORE_GIVING_UP} sweeps "
              f"in a row, or for {args.c7_probation_minutes:.0f} minutes, the "
              "sweep is turned off and BOTH intervals above revert to every "
              "cycle -- C-7 is the cheap source, not the only one, and "
              "those 39 single polls are what is left without it.")
    # A FLAG THAT LETS A SERVER MOVE MONEY ONTO THE MACHINE announces
    # itself, loudly, every start. The standing posture is read-only to
    # the EGM; anything that reverses it should be impossible to run for
    # a week without noticing.
    if args.allow_server_aft:
        if not args.serve_host_requests:
            print("  --allow-server-aft WITHOUT --serve-host-requests does "
                  "nothing: host_requests is the channel an AFT push "
                  "arrives on, and nothing is reading it.")
        else:
            print("  ** --allow-server-aft: the SERVER MAY MOVE MONEY ONTO "
                  f"THIS MACHINE (§8.3), up to {AFT_PUSH_MAX_PER_RUN} "
                  f"pushes and {AFT_PUSH_MAX_TOTAL_CENTS / 100:,.2f} "
                  f"total this run, no more than one every "
                  f"{AFT_PUSH_MIN_INTERVAL_S:.0f}s. Without this flag "
                  "the gateway is read-only to the EGM and refuses pushes.")
    # A default that changes what goes on the wire has to announce itself.
    # Nobody reads a unit file to find out why a sweep got shorter.
    if args.drain_priority:
        print(f"  drain priority ON (default): above "
              f"{DRAIN_ENTER_FRACTION * 100:.0f}% of the collectable event "
              f"budget the optional sweeps are deferred and the slots spent "
              f"on general polls; resumes below "
              f"{DRAIN_LEAVE_FRACTION * 100:.0f}%. Coin in, coin out and "
              f"games played are read every cycle regardless.")
    else:
        print("  drain priority OFF (--no-drain-priority): the full sweep "
              "runs however busy the cabinet gets. Events the queue drops "
              "while it runs are gone -- no meter carries them.")

    if args.server_ticket_authority:
        conn.executescript(VALIDATION_QUERIES_SCHEMA)
        conn.commit()
        state.server_ticket_authority = True
        state.ticket_query_timeout_s = args.ticket_query_timeout
        state.ticket_query_backoff_s = args.ticket_query_backoff
        print(f"  ticket-in: SERVER authority (§9). Each escrowed ticket is "
              f"asked of the server through validation_queries; no answer in "
              f"{args.ticket_query_timeout:.1f}s refuses it with 0x80. "
              f"`python3 -m gateway.client` must be running against this "
              f"database, or every ticket is handed back.")

    # BEFORE ANYTHING READS THE WIRE. A cabinet left in real time event mode
    # by an unclean stop answers every general poll with its own address byte,
    # and each mis-read poll eats one byte of a Table 12.5 frame and misframes
    # the long polls after it. An interrogation run in that state produces
    # identity and configuration readings that look fine and are not.
    framing, probed_code = recover_stuck_rte(client)
    print(f"  framing check: {framing}")
    # STILL STUCK IS A COUNTED, ESCALATING FACT, not a line of output.
    #
    # LAB-PENDING 19: the detection was never the gap. On 2026-11-29 this
    # check reported the stuck mode correctly and the run then went on
    # into an interrogation that could not succeed in that framing, died,
    # and systemd started another -- which detected and reported it
    # again. Nothing was alerted and no row recorded the stuck state, so
    # the server saw a gateway connecting and disconnecting rather than a
    # cabinet that needs a power cycle.
    framing_stuck = framing_is_stuck(framing)
    if framing_stuck:
        stuck_starts = record_rte_framing_stuck(
            conn, utc_now(), probed_code, f"framing check: {framing}")
        print(f"  this is start {stuck_starts} in a row that could not "
              f"clear it (alert at {RTE_STUCK_STARTS_BEFORE_ALERT}).")
    else:
        record_rte_framing_ok(conn, utc_now())
        stuck_starts = 0
    if probed_code is not None and probed_code != ExceptionCode.NONE:
        # The probe consumed a real exception. It predates this run's
        # reconciliation window, same as the startup drain below.
        _dispatch_exception(client, conn, utc_now(), probed_code,
                            source="startup-backlog", state=state)
        _safe_commit(conn, utc_now())

    # READY only once the port is open and the config has been accepted,
    # so Type=notify means "started" rather than "the process exists". A
    # unit that reports ready before it can poll hides its own worst
    # failure.
    if _watchdog_setup():
        _watchdog_notify(b"READY=1")
        _watchdog_notify(b"STATUS=polling")

    # A PREVIOUS RUN MAY HAVE DIED HOLDING A LOCKOUT. Before anything
    # else touches the cabinet, and unconditionally -- not behind the
    # flag -- because the row may have been written by a run that HAD the
    # flag and this one may not. A cabinet left unplayable must not stay
    # that way because the operator removed an argument.
    release_orphaned_lockout(client, conn, utc_now())

    # AND LOCK IT OUT BEFORE THE INTERROGATION, NOT AFTER.
    #
    # Operator, 2026-11-29: "let's say gateway needs to interrogate the
    # egm for any reason, and c7 cross check is also necessary; machine
    # will be remotely disabled for gaming until a verdict is clear."
    #
    # The first version armed in the first poll cycle, which is AFTER
    # interrogation returns -- and interrogation took 46.2s on asset 246
    # while the cabinet stayed fully playable. Forty-six seconds of play
    # on a gateway that had no idea yet whether this cabinet's C-7 told
    # the truth, which is the thing the feature exists to prevent.
    #
    # It may also be the cure for the livelock of 02:0x: interrogation is
    # ~150 long polls and a cabinet in continuous play pre-empts each of
    # them 24 times until it fails, and LP 0x0E 00 with it. Locking play
    # out first stops the flood that breaks the interrogation.
    #
    # Safe only because release_orphaned_lockout() exists: the 90s bound
    # lives inside this process and interrogation is exactly where a
    # watchdog abort would land.
    if args.disable_gaming_until_c7_verdict and c7_question_open(state):
        state.c7_gate_armed_for = (state.epoch_id,)
        # THE LINK FIRST. Operator, 2026-11-29: "One thing we have to be
        # sure before sending the lockup signal is to make sure that sas
        # communication is successful." His 12:14 run was straight after a
        # power outage and the cabinet was probably not awake; the lockout
        # went out anyway and cannot have landed.
        if seed_meter_baseline(client, state, utc_now()):
            arm_c7_play_lockout(client, conn, state, utc_now(),
                                time.monotonic(),
                                args.c7_verdict_timeout_seconds)
        else:
            print("NOT locking this cabinet out of play: it has not "
                  "answered a long poll yet, so there is no evidence the "
                  "SAS link is up and an LP 0x01 sent into silence would "
                  "be recorded as a lockout that never happened. The "
                  "cycle's own identity check will reopen this.")
            state.c7_gate_armed_for = ()

    # AND NOW TRY THE ESCAPE AGAIN, BECAUSE THE FLOOD IS WHAT WAS WINNING.
    #
    # The comment on the lockout above already guessed this: "Locking play
    # out first stops the flood that breaks the interrogation." It was
    # right and it was in the wrong place -- recover_stuck_rte() runs
    # BEFORE the lockout, which is correct (nothing should read the wire
    # before the framing is probed) and means its LP 0x0E 00 goes into a
    # cabinet at full event rate, where SS12.3 pre-empts it every time.
    #
    # Here the cabinet is locked out of play. The flood is draining
    # rather than being produced. One more long poll, and the measured
    # cause of the livelock is no longer present. This is the step that
    # lets a stuck cabinet recover WITHOUT anybody walking to it.
    if framing_stuck and state.gaming_disabled_at is not None:
        if _retry_rte_escape(client, conn, state, utc_now(),
                             "now that play is locked out",
                             recovered_by="startup"):
            framing_stuck = False
            print("  RECOVERED. The lockout is what cleared it, so no "
                  "power cycle is needed.")
    elif framing_stuck:
        # AND IF NOTHING IS HOLDING A LOCKOUT, BORROW ONE FOR A MOMENT.
        #
        # THE GAP LAB-PENDING 19 NAMED: the retry above needs a lockout to
        # already be held, which means --disable-gaming-until-c7-verdict
        # is set AND the C-7 question is open. On every other gateway a
        # stuck cabinet counted, escalated, refused to interrogate, and
        # waited for somebody to walk over.
        #
        # HIS DECISION, 2026-12-05, of the three options in that item:
        # "my decision is send LP 0x01 purely for the escape ... The
        # lockup will be momentarily; so it doesn't hurt anything."
        #
        # NOT behind a flag, deliberately. His rule: "We're getting the
        # gateway ready for a live floor, We can't use two different
        # parameters (1 for lab and another 1 for the floor)." The bounds
        # that make it safe are in the function, not in an argument.
        if rte_escape_under_brief_lockout(client, conn, state, utc_now(),
                                          recovered_by="startup"):
            framing_stuck = False
            print("  RECOVERED. The brief lockout is what cleared it, so "
                  "no power cycle is needed and nobody has to walk over.")

    # THE GATEWAY SPENT ITS OWN RESTART AND THE CABINET IS STILL STUCK.
    #
    # This is the contract the other agent asked for in place of a column
    # of their own: *"If your self-restart ends in the same flag being set
    # when the cabinet is still stuck afterwards, I need no new column and
    # my restart rung simply stops being reached."*
    #
    # `escalated_at` already means exactly this to the ladder -- the
    # operator ruled on 2026-12-09 that it enters at the REBOOT rung --
    # and the meaning is the same whether the evidence is three stuck
    # STARTS or one restart this gateway asked for itself and watched
    # fail. Both say: a restart does not fix this cabinet.
    #
    # Set AFTER the start-up escape, because the escape is the thing that
    # might still have cleared it; before it, this would be a verdict on a
    # remedy that had not been tried yet.
    if framing_stuck:
        escalate_spent_self_restart(conn, utc_now())

    if args.interrogate_on_connect and framing_stuck:
        # REFUSING TO INTERROGATE IN FRAMING WE HAVE ALREADY DECIDED TO
        # DISBELIEVE. recover_stuck_rte()'s docstring: "The identity and
        # configuration an interrogation reads in that state cannot be
        # trusted."
        #
        # Running it anyway spent ~150 long polls to produce numbers we
        # had decided in advance were wrong -- and it is the step that
        # killed the run, because a misframed reply reaches a decoder as
        # garbage and raises something that is not a SASError, which the
        # except clause below does not catch. That exception reached
        # main()'s handler, exited non-zero, and systemd started the whole
        # thing again. THAT is the restart loop, and this is the line that
        # ends it.
        #
        # It is also why nothing here exits. A gateway that stays up
        # saying "this cabinet needs a power cycle" is worth more than one
        # that disappears and leaves a flapping unit as the only symptom.
        print("NOT interrogating this cabinet: its framing is stuck, so "
              "every reading would be misframed -- and interrogating in "
              "that state is what killed previous runs. This gateway "
              "stays up and keeps polling; the identity check in the "
              "cycle reopens the question once the framing clears.")
        _record_poll_error(
            conn, utc_now(), "interrogation", "SkippedStuckFraming",
            "startup interrogation skipped: real time event mode is still "
            "on, so identity and configuration readings cannot be trusted")
    elif args.interrogate_on_connect:
        print("Interrogating the machine (identity, features, every game, "
              "ticket history)...")
        # THE HEARTBEAT IS NOT OPTIONAL HERE, and this call used to omit it.
        #
        # interrogate()'s own docstring says so in as many words: ~150 long
        # polls, "thirteen seconds of not draining the exception queue --
        # longer than the queue takes to overflow on a machine being played.
        # An interrogation that ran without draining would cause exactly the
        # loss it exists to detect, and would do it silently, at the moment
        # its output is most trusted." The comms_restored caller passed one;
        # this one did not, so every run began with a blind window.
        #
        # Pacing made it worse rather than better. At the 88 ms a sweep
        # measured, 150 polls is ~13s; at --min-poll-interval 0.3 it is ~45s,
        # against a 20-deep queue (§2.2.1) that a played cabinet fills in
        # roughly eight. Every soak since pacing landed therefore started by
        # overflowing the queue and losing whatever was in it -- the first
        # mechanism found here that DESTROYS events rather than merely
        # delaying them.
        #
        # rte=False is correct: real time event reporting is enabled further
        # down, after this returns, so the replies here are ordinary single
        # bytes and general_poll_rte() would mis-frame them.
        startup_codes: list = []
        startup_heartbeat = _make_heartbeat(client, conn, utc_now(),
                                            startup_codes, rte=False,
                                            state=state)
        # GIVE PLAY BACK THE MOMENT THE IDENTITY IS KNOWN, not when the
        # whole interrogation finishes. See interrogate()'s hook for the
        # operator's wording and for why this reverses his earlier ruling.
        #
        # The restore is the ONLY thing that can release here: a cabinet
        # with no stored verdict stays locked out and reaches its verdict
        # the way it always did. So this cuts the lockout on a known-good
        # cabinet from ~47s to the identity read, and changes nothing at
        # all on a new one.
        def _release_if_already_verified(_identity) -> None:
            if state.gaming_disabled_at is None:
                return
            if restore_c7_verdict(conn, state, utc_now()):
                release_c7_play_lockout(client, conn, state, utc_now(),
                                        time.monotonic(),
                                        args.c7_verdict_timeout_seconds)

        try:
            interrogate(client, conn, state, utc_now(), reason="first_connect",
                        heartbeat=startup_heartbeat,
                        on_identity_known=_release_if_already_verified)
        except SASError as e:
            print(f"  interrogation failed: {type(e).__name__}: {e}", file=sys.stderr)
            print("  Continuing; the cycle's own identity check still runs.",
                  file=sys.stderr)
        # Whatever the heartbeats drained predates the first meter baseline,
        # so it carries the same source label as the startup backlog: real,
        # recorded, and explicitly outside this run's reconciliation window.
        if startup_codes:
            drain_now = utc_now()
            print(f"  {len(startup_codes)} event(s) drained by the interrogation's "
                  "heartbeats; stored as source 'startup-backlog'.")
            # FOUR, not three. The heartbeat's `seen` entries gained the
            # time each event was drained on 2026-11-12; this consumer was
            # missed and the poller crashed on its first start with
            # "too many values to unpack (expected 3)" -- after a 58.9 s
            # interrogation, so it looked like the interrogation had
            # failed rather than the line below.
            for code, hb_fields, _hb_source, hb_at in startup_codes:
                print(f"  exception 0x{code:02X} during interrogation: "
                      f"{describe_exception(code)}")
                _clarify = clarify_exception(code)
                if _clarify:
                    print(f"      ^ {_clarify}")
                # The event's OWN time, not drain_now. An interrogation is
                # ~150 long polls; stamping its backlog with one instant
                # is the same bug this change set out to fix.
                _dispatch_exception(client, conn, hb_at or drain_now, code,
                                    source="startup-backlog", state=state,
                                    fields=hb_fields)

    if not args.interrogate_on_connect and not args.skip_ticket_out_backfill:
        print("Reading the existing ticket-out buffer (indices 1-31, non-destructive)...")
        found = backfill_ticket_out_history(client, conn)
        print(f"  {found} ticket-out record(s) found and stored.")

    if args.seed_validation_pool:
        added = seed_validation_pool(conn, args.seed_validation_pool)
        available = conn.execute("SELECT COUNT(*) FROM validation_pool WHERE status = 'available'").fetchone()[0]
        print(f"  validation_pool: added {added} test number(s), {available} available (lab numbers, not server-issued).")

    # SIGTERM and SIGHUP must reach the teardown, not bypass it.
    #
    # Python does not raise on either by default: the process simply dies and
    # no finally block runs. For an unattended overnight run that is the
    # difference between a machine handed back in the ordinary polling mode
    # and one left in real time event reporting -- where every other tool in
    # this repository reads the Table 12.5 address byte as an exception code
    # and sees a flood of phantom 0x01s, until someone power cycles the
    # cabinet or runs exception_monitor.py --disable-rte against it.
    #
    # SIGHUP matters as much as SIGTERM here: it is what a dropped SSH
    # session sends, which is exactly how a soak started from a terminal
    # tends to end.
    def _stop(signum, _frame):
        raise KeyboardInterrupt(f"signal {signum}")

    for _sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if _sig is None:
            continue
        try:
            # An INHERITED SIG_IGN is a deliberate instruction from whoever
            # started us, and installing a handler over it silently revokes
            # their protection. nohup sets exactly this for SIGHUP, so the
            # first version of this block turned `nohup ... &` from "survives
            # a dropped SSH session" into "stops cleanly on one" -- the exact
            # opposite of why the handler was added, and invisible until an
            # overnight run came back shorter than it should have been.
            if signal.getsignal(_sig) == signal.SIG_IGN:
                continue
            signal.signal(_sig, _stop)
        except (ValueError, OSError):
            pass  # not the main thread, or a platform without it

    rte_on = False
    if args.rte:
        # Enabling is the easy half. Guaranteeing it is turned off again is
        # the half that matters: a machine left in real time event mode
        # answers every later general poll with a Table 12.5 message, which a
        # client expecting a single byte cannot frame at all -- so a crash
        # here would leave the cabinet unreadable by this tool's own default
        # mode until someone power-cycled it.
        state.rte_wanted = True
        try:
            client.enable_real_time_events(True)
            rte_on = True
            state.rte_enabled = True
            print("  RTE ENABLED (LP 0x0E): exceptions arrive as Table 12.5 events "
                  "with data, stored in machine_events.rte_fields.")
        except SASError as e:
            print(f"  Could not enable RTE: {type(e).__name__}: {e}", file=sys.stderr)
            print("  Starting in the ordinary polling mode and RETRYING every "
                  "cycle. A cabinet that is still booting -- the usual case "
                  "after a power cut, since the gateway comes back first -- "
                  "will be switched over as soon as it answers.", file=sys.stderr)

    # Drain whatever the machine had queued BEFORE this run, so the first
    # meters_history row is a clean baseline.
    #
    # §2.2.1's queue is non-volatile and the machine fills it whether or not
    # a host is listening. A cabinet played for ten minutes with no gateway
    # attached hands the first poll a full queue -- and, if it overflowed
    # while nobody was polling, a pending exception 0x70 that has nothing to
    # do with this run's polling rate.
    #
    # Without this drain those events land in the first cycle, stamped with
    # the first cycle's timestamp, and are then reconciled against a meter
    # delta that begins after them. Measured on the lab cabinet: 13 games'
    # worth of events arrived in cycle 1 against a window in which the meters
    # moved 11 games, and the reconciliation reported 13 phantom "lost"
    # events in a run that had lost nothing.
    drained = 0
    if rte_on or True:  # the queue predates the run in either mode
        start_now = utc_now()
        for _ in range(STARTUP_DRAIN_MAX):
            try:
                if rte_on:
                    event = client.general_poll_rte()
                    if event is None or int(event.code) == ExceptionCode.NONE:
                        break
                    code, fields = int(event.code), (event.fields or None)
                else:
                    code, fields = client.general_poll(), None
                    if code == ExceptionCode.NONE:
                        break
            except SASError:
                break
            drained += 1
            _dispatch_exception(client, conn, start_now, code,
                                source="startup-backlog", state=state, fields=fields)
        if rte_on:
            for event in client.drain_rte_events():
                drained += 1
                _dispatch_exception(client, conn, start_now, int(event.code),
                                    source="startup-backlog", state=state,
                                    fields=(event.fields or None))
        if drained:
            print(f"  drained {drained} event(s) the machine had queued before this "
                  f"run started; they are stored as source 'startup-backlog' and "
                  f"are NOT part of this run's reconciliation window.")
            if drained >= STARTUP_DRAIN_MAX:
                print(f"  (hit the {STARTUP_DRAIN_MAX}-poll drain cap -- the machine "
                      f"still had more queued. Anything left will arrive in cycle 1.)")

    # THE BASELINE IS TAKEN HERE, NOT BEFORE THE LOCKOUT, and the
    # difference is twenty-one seconds of a cabinet standing idle.
    #
    # The read before arm_c7_play_lockout() proves the SAS link, which is
    # the operator's rule and the only job it can do: it happens before
    # LP 0x01, so the cabinet is still playing, and §7.4.1 lets it finish
    # the game in progress. Measured on asset 246 at 19:36 -- seed at
    # 19:36:02, first poll cycle at 19:36:50, and the counters had moved
    # in between, so machine_moved_this_cycle() said "moved" (correctly)
    # and the verdict fell to the SECOND cycle at 19:37:49.
    #
    # By this point the interrogation has run for ~47s and the lockout
    # has long since taken effect, so one more LP 0x0F costs one exchange
    # and leaves a baseline from a cabinet that has actually stopped. The
    # first poll cycle can then decide at the end of its own sweep
    # instead of the end of the next one.
    #
    # Conditional on holding a lockout: on every other run the first
    # cycle's own "unknown counts as moved" is the right answer and this
    # would be a poll spent buying nothing.
    # DOES THIS CABINET ALREADY HAVE A VERDICT? Operator, 2026-11-29:
    # "if the verdict is to keep, we can unlock the machine. otherwise
    # lockup will continue until c7 verdict is reached."
    #
    # Here, and not before the lockout: the identity has to be READ
    # before it can be trusted, and reading it is what the interrogation
    # just did. A known-good cabinet is therefore locked out for the
    # interrogation itself -- ~47s rather than ~86s -- and released on
    # this line. Cutting that to zero would mean believing the cabinet's
    # identity before checking it, which is the one thing the lockout
    # exists to prevent, and the operator's answer was unambiguous: "The
    # thing I prioritize is the integrity."
    #
    # STILL HERE AFTER THE EARLY RELEASE, and not redundant. The hook
    # above fires only on the first_connect interrogation; this covers
    # the paths that do not run one, and the cabinet whose early release
    # raised. Both calls are idempotent -- release_c7_play_lockout()
    # returns on gaming_disabled_at being None, and a re-stamped verdict
    # is silent -- so the second visit costs nothing and says nothing.
    if restore_c7_verdict(conn, state, utc_now()):
        release_c7_play_lockout(client, conn, state, utc_now(),
                                time.monotonic(),
                                args.c7_verdict_timeout_seconds)
    elif state.gaming_disabled_at is not None:
        seed_meter_baseline(client, state, utc_now())

    print("Ctrl-C to stop." if args.cycles == 0 else f"Will stop after {args.cycles} cycle(s).")

    # The run announces itself to the DATABASE, not just to stdout. See the
    # poller_lifecycle comment in SCHEMA: a 'started' with no 'stopped' is
    # what proves the process was killed rather than asked to stop.
    _record_lifecycle(conn, "started", reason=None)
    stop_reason = "end of run"
    # The rate to go back to. Read off the transport, which is where pacing
    # is enforced, rather than from args -- the thing restored must be the
    # thing that was in force.
    state.normal_poll_interval = getattr(
        getattr(client, "transport", None), "_min_poll_interval", 0.0) or 0.0
    state.baseline_capacity = (
        1.0 / state.normal_poll_interval if state.normal_poll_interval else 0.0)
    # The first cycle has no previous reset to measure from. Anchor it here
    # so it divides by its own elapsed time rather than by the epoch.
    state.events_window_mono = time.monotonic()

    cycle = 0
    reconnect_attempt = 0
    # Read for the reconnect flag only; the client itself was built
    # from this same file by connect_from_config() above.
    cfg = load_config(args.config)
    try:
        # THE RECONNECT LOOP, nested INSIDE the existing try so the finally
        # below still runs exactly once. Wrapping the whole block instead
        # would close the port and the database on every reconnect, which
        # is the opposite of the point.
        while True:
            try:
                while args.cycles == 0 or cycle < args.cycles:
                    cycle += 1
                    # THE BACKSTOP KEEPALIVE: this loop turning is the
                    # liveness the watchdog is actually asking about.
                    #
                    # The per-attempt feed inside the sweep covers a slow
                    # or failing sweep; this covers a cycle that never
                    # reaches the sweep at all -- an exception on the way
                    # in, a cadence that skipped every optional poll, a
                    # cabinet answering nothing. A poller genuinely wedged
                    # inside a blocking read never gets back here, so it
                    # is still killed, which is the whole purpose of
                    # WatchdogSec=60.
                    _watchdog_notify()
                    poll_and_log(
                        client,
                        conn,
                        state,
                        history,
                        db_size_warning_mb=args.db_size_warning_mb,
                        full_meter_sweep=not args.skip_full_meter_sweep,
                        table_c7_sweep=not args.skip_table_c7_sweep,
                    table_c7_interval=args.table_c7_interval,
                        validation_meters_sweep=not args.skip_validation_meters_sweep,
                        full_meter_interval=args.full_meter_interval,
                        validation_meters_interval=args.validation_meters_interval,
                        disable_gaming_until_c7_verdict=(
                            args.disable_gaming_until_c7_verdict),
                        c7_verdict_timeout_seconds=(
                            args.c7_verdict_timeout_seconds),
                        c7_probation_minutes=args.c7_probation_minutes,
                        heartbeat_every=args.heartbeat_every,
                        credit_poll_every=args.credit_poll_every,
                        serve_host_requests=args.serve_host_requests,
                        allow_server_aft=args.allow_server_aft,
                        last_accepted_bill_poll=not args.skip_last_accepted_bill_poll,
                        interval=args.interval,
                        general_poll_retries=args.general_poll_retries,
                        pool_age_alert_hours=args.pool_age_alert_hours,
                        pool_depth_alert=args.pool_depth_alert,
                        rte=rte_on,
                        comms_gap_seconds=args.comms_gap_seconds,
                        drain_priority=args.drain_priority,
                        drain_fast_poll=args.drain_fast_poll,
                        drain_fast_poll_interval=args.drain_fast_poll_interval,
                        burst_preemptions=args.drain_burst_preemptions,
                        drain_fast_poll_fallback=args.drain_fast_poll_fallback,
                        play_params=play_params,
                    )
                    # Under drain priority this is general polls, not sleep: the
                    # inter-cycle gap is the largest uninterrupted block of time in
                    # the loop, and during a burst it is the worst possible moment
                    # to stop collecting.
                    _drain_sleep(client, conn, state, args.interval, rte=rte_on)
            except OSError as e:
                # pyserial raises OSError when the adapter goes. A SASError
                # is a poll that failed; this is the PORT failing, and it is
                # the only exception worth reopening for.
                if not (cfg.reconnect
                        and reconnect_attempt < RECONNECT_MAX_ATTEMPTS):
                    raise
                try:
                    client = reconnect_serial(args.config, args, conn, state,
                                              utc_now, reconnect_attempt)
                    reconnect_attempt = 0
                except Exception:  # noqa: BLE001 - still gone; count and retry
                    reconnect_attempt += 1
                    if reconnect_attempt >= RECONNECT_MAX_ATTEMPTS:
                        # SAY SO BEFORE EXITING. The client process keeps
                        # running and keeps heartbeating, so this row is how
                        # the server learns the cable is still out rather
                        # than merely that this poller stopped writing.
                        record_sas_link(
                            conn, "down", utc_now(),
                            attempt=RECONNECT_MAX_ATTEMPTS,
                            max_attempts=RECONNECT_MAX_ATTEMPTS,
                            detail="gave up reopening the port; supervisor restarting")
                        print(f"[{utc_now()}] giving up after "
                              f"{RECONNECT_MAX_ATTEMPTS} reconnect attempts; "
                              "letting the supervisor restart from the config.")
                        raise e from None
                continue
            break
    except KeyboardInterrupt as e:
        reason = f" ({e})" if str(e) else ""
        # "signal 15" when logind, a supervisor or soak_cycle.sh asked;
        # bare KeyboardInterrupt when a person pressed Ctrl-C. Different
        # causes, and until now they were distinguishable only in a log
        # file that outlived nothing.
        stop_reason = str(e) or "KeyboardInterrupt (Ctrl-C)"
        print(f"\nStopped{reason}.")
    except Exception as e:  # noqa: BLE001 - see below; must not end as a traceback
        # A USB-serial adapter that re-enumerates mid-run (unplugged,
        # power-saved, or a flaky cable) raises out of pyserial, not as a
        # SASError, so it lands here rather than being absorbed as a
        # failed poll. There is deliberately no reconnect loop: silently
        # reopening a port hides a physical fault that someone should be
        # told about, and reopening the WRONG device after a re-enumeration
        # (ttyUSB0 coming back as ttyUSB1, with another machine's adapter
        # now on ttyUSB0) would log one machine's meters under another's
        # name. Exiting non-zero hands recovery to a process supervisor,
        # which restarts from the config and so re-resolves the port by
        # name. Everything already committed to SQLite is safe; the
        # finally-block close below still runs.
        stop_reason = f"{type(e).__name__}: {e}"
        print(f"\nPolling stopped: {type(e).__name__}: {e}", file=sys.stderr)
        # DO NOT BLAME THE CABLE FOR A BUG IN THIS PROGRAM.
        #
        # 2026-11-14T18:49:11, one second after a §8.7 AFT decline went
        # out, the operator's run died with "IndexError: index out of
        # range" -- a short Table 8.3c response walking off the end of an
        # unbounded parser -- and this handler answered "The serial port
        # failed mid-run. The usual cause is the adapter disconnecting or
        # re-enumerating." He went and looked at the cable. The adapter
        # was fine.
        #
        # That story is right for an OSError out of pyserial, which is
        # what a re-enumeration raises. It is wrong, and expensively
        # wrong, for a logic error, which needs a traceback instead --
        # and needs the reader told that restarting will hit the same
        # path again, because "run it under a supervisor" is the one
        # piece of advice that makes a crash loop.
        if isinstance(e, OSError):
            print(
                "\nThe serial port failed mid-run. The usual cause is the adapter "
                "disconnecting or re-enumerating. Data already written to the database "
                "is intact. Run this under a supervisor (systemd 'Restart=always') so a "
                "gateway recovers on its own — see MANUAL.md §4.6.",
                file=sys.stderr,
            )
        else:
            import traceback
            # A SUPERVISOR IS STILL WANTED. IT JUST CANNOT FIX THIS.
            #
            # This text used to read "a supervisor will NOT help".
            # Correct about the bug, wrong as operational advice, and
            # the operator said why on 2026-11-15: after commissioning
            # the server re-provisions the HMAC key, so the one a
            # technician saw stops working and they have no SSH. "we
            # don't want them to restart the gateway through its power
            # button" either. A headless gateway that will not restart
            # itself is a site visit.
            #
            # So: restart, and make the restart RATE the signal. Every
            # start writes an interrogations row with
            # reason='first_connect' AND a poller_lifecycle row carrying
            # the reason the last run ended, and both of those tables are
            # drained to the server. A burst of them is a crash loop and
            # is visible without anyone logging in.
            #
            # THAT SENTENCE WAS FALSE UNTIL 2026-11-16, and it is worth
            # saying why rather than just correcting it. The gate is not
            # NEVER_DRAINED -- that holds one table, meters_current.
            # drain_tables() ships a table if it has BOTH `id` and
            # `synced_at`, discovered from the database rather than from
            # a list, and neither of these two had synced_at. So the
            # signal this paragraph promises never left the gateway, and
            # a real crash loop ran for an hour with the server seeing
            # nothing. Found by running the query that was meant to
            # confirm the claim: `no such column: synced_at`.
            #
            # tests/test_handpay_queue_drain.py now asserts that what this
            # comment promises is what drain_tables() delivers, in both
            # directions, so the two cannot drift apart again.
            print(
                "\nTHIS IS A BUG IN THE POLLER, NOT A CABLE OR AN ADAPTER. The "
                "serial port did not fail; this program raised an error it does "
                "not handle, and data already written to the database is "
                "intact.\n"
                "A supervisor SHOULD restart this -- a headless gateway has no "
                "one to do it by hand -- but it cannot fix the bug, so expect "
                "the same crash again. What makes that visible is the restart "
                "rate: each start writes an interrogations row that drains to "
                "the server, so a crash loop shows up there as a burst of "
                "first_connect. Use a start limit so it backs off instead of "
                "thrashing the card.\n"
                "The traceback below is the thing to report.",
                file=sys.stderr,
            )
            traceback.print_exc()
        return 3
    finally:
        # state.rte_enabled, NOT the startup-time rte_on: a run that enabled
        # RTE on a later cycle (because the cabinet was still booting) must
        # still disable it on the way out, or it is left in Table 12.5
        # framing for the next tool to misread.
        # BEFORE the RTE teardown, which is itself a long poll: a run that
        # died mid-burst must not hand the cabinet back still being polled
        # at 40 ms, and must not send its last messages at that rate either.
        # GIVE PLAY BACK ON THE WAY OUT. FIRST, before anything else here
        # can fail.
        #
        # --disable-gaming-until-c7-verdict is bounded by a 90s timer that
        # only exists inside a RUNNING poller. A SIGTERM, a crash or a
        # systemd restart while the lockout is held leaves LP 0x01 standing
        # with nothing left to clear it -- and the restarted process has a
        # fresh PollState, so it will not undo a lockout it has no record
        # of placing, while it WILL arm another. In the crash loop of
        # 2026-11-29 01:5x that is LP 0x01 on every restart and LP 0x02
        # never: a cabinet disabled for good by a feature whose whole
        # safety argument is that it cannot be.
        #
        # Only ever our own lockout, the same rule as everywhere else, and
        # a failure here is reported rather than raised: the database still
        # has to be closed below.
        if state.gaming_disabled_at is not None:
            try:
                client.send_startup()
                state.gaming_disabled_at = None
                print("play given back (LP 0x02) on the way out: this "
                      "gateway was holding a Table C-7 lockout.")
            except SASError as e:
                print(f"WARNING: COULD NOT GIVE PLAY BACK on the way out "
                      f"({type(e).__name__}: {e}). THIS CABINET MAY BE LEFT "
                      "LOCKED OUT. Clear it with 'python3 "
                      "examples/play_lockout.py <gateway.ini> --enable' once "
                      "this process has released the serial port.",
                      file=sys.stderr)
        if state.fast_poll_active and state.normal_poll_interval > 0:
            if _set_poll_interval(client, state.normal_poll_interval):
                state.fast_poll_active = False
                print(f"poll rate restored to "
                      f"{state.normal_poll_interval:.3f}s on the way out.")
        if state.rte_enabled or rte_on:
            # Before the database closes, so a last interleaved event still
            # lands, and before the port does, so the machine is handed back
            # in the mode every other tool here expects.
            try:
                client.enable_real_time_events(False)
                print("RTE disabled; exceptions are single-byte codes again.")
            except SASError as e:
                print(f"WARNING: could not disable RTE ({type(e).__name__}: {e}). "
                      "This machine will keep answering general polls with Table "
                      "12.5 messages until it is power cycled or "
                      "'exception_monitor.py <port> --disable-rte' is run against "
                      "it. §12 requires a power-up default of ordinary polling.",
                      file=sys.stderr)
            for event in client.drain_rte_events():
                _dispatch_exception(client, conn, utc_now(), int(event.code),
                                    source="rte-interleaved",
                                    fields=(event.fields or None))
        # LAST, so it is written even when the RTE teardown above fails --
        # and so that a row recording "could not disable RTE" is impossible
        # to confuse with no row at all.
        _record_lifecycle(conn, "stopped", reason=stop_reason)
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
