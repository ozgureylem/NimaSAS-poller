# The gateway's link to a server

The Linux migration specification (V2) divides the gateway into two
processes (§4.3): the **poller**, which owns the serial port, and the
**gateway client**, which owns the connection to the server. This
document is the client's side of that connection: how a gateway is
pointed at a server, what it does there, and the wire the two speak.

| | what | where | runs on |
|---|---|---|---|
| 1 | gateway client | `python3 -m gateway.client` | the gateway (Linux) |
| 2 | ticket-in asked of the server | `sql_poll_logger.py --server-ticket-authority` | the gateway |

**What is here and what is not.**

- Everything a gateway runs is in this repository, including its whole
  half of the link.
- **No server is in this repository.** The poller works without one: it
  polls, records, and prints tickets from a pool. To use the link you
  need a server that speaks §2 below. The project's own server, and the
  guide to running it, are kept in the private repository.
- §2 is complete enough to build a server from: the frame, the
  authentication, the sequence rule, every message and its fields. Where
  the specification names a message but not its fields, the field names
  here are this project's proposals (marked †).

Nothing here changes a gateway that is not asked to use it. Without
`--server-ticket-authority` the poller behaves exactly as before, and the
poller never imports the `gateway` package.

---

## 1. The gateway's side

The server prints a commissioning line for each gateway. Run it **with
`/PATH/TO/POLLER.sqlite3` replaced by the database file the poller
writes**:

```
cd /PATH/TO/NimaSAS
python3 -m gateway.client commission --db /PATH/TO/POLLER.sqlite3 --client-id LAB-001 --server-host 192.168.1.50 --server-port 5020 --server-public-key ...
```

**There is no `--hmac-key` flag.** The command stops and asks for the
key, and does not echo it as you type — §10.5 has the technician enter
the key on the device. A key passed as an argument is readable by every
user on that box through `ps` and is kept in shell history for ever.
For automation, `--hmac-key-file` and `--hmac-key-stdin` take it from a
file or a pipe.

**The `cd` is part of the command.** `python3 -m gateway.client` only
resolves from the repository directory; run it anywhere else and python
answers `No module named 'gateway'`, which names neither the directory
nor the fix.

The server cannot know the database path, so it prints a placeholder
rather than a guess — and the placeholder is deliberately one that
cannot work if pasted unedited. **The client and the poller must be on
the same file.** On two different files the client still connects, fills
a pool and drains — and never sees a ticket-in question, so every ticket
is refused after the timeout with nothing visibly wrong.

It writes `<database name>.linkkey.json` beside the database, mode `0600`.

Start the client. It never opens the serial port, so it runs beside a
poller that is already polling:

```
python3 -m gateway.client run --db gateway.sqlite3
```

`deploy/nimasas-gateway-client.service` runs the same thing under systemd.
It is deliberately a different unit from the poller's: the poller's has
the serial port and `PrivateNetwork=yes`; this one has the network and no
devices.

**What happens the moment it connects — read before you start it.** A
server that has never issued this gateway a number does not know any
`available` number in its pool (from `--seed-validation-pool`, or
inserted by hand). It sends a `POOL_REPLACE`: those rows become `revoked`
(kept, never deleted) and signed, server-issued numbers take their
place. `assigned` rows — printed tickets — are not touched.

**The key typed at commissioning is replaced on first contact.** It is
provisional: the two ends derive a new key by an exchange (`ROTATE_KEY`,
§2) and the typed one stops working. The new key is never sent. A
gateway is given nothing — no pool, no drain, no ticket answered — until
that has happened, which takes a fraction of a second.

A database that has never been drained holds its whole history as
undrained rows. The ticket tables go first, but `machine_events` from
weeks of soaks will follow, 25 rows at a time. To send only what the
ticket test needs:

```
python3 -m gateway.client run --db gateway.sqlite3 --drain-tables ticket_out_history,ticket_in_events,ticket_in_completions,handpay_queue
```

### 1.1 Ticket-in from the server

Restart the poller with one more flag:

```
python3 examples/sql_poll_logger.py gateway.ini --db gateway.sqlite3 --rte --server-ticket-authority
```

Now, on exception `0x67`, the poller reads the ticket (LP `0x70`), writes
its question to the `validation_queries` table and waits up to
`--ticket-query-timeout` (2 s). The client sends `VALIDATION_QUERY`, the
server answers, and the poller sends LP `0x71` with **the server's code
and the server's amount**. If no answer arrives the ticket is refused with
`0x80` and handed back, and for `--ticket-query-backoff` (30 s) further
tickets are refused without asking (§9.2).

This is the only ticket-in path there is. The gateway never decides what
a ticket is worth, so a server outage halts ticket-in by design; cashout
is unaffected, because it is answered from the pool.

---

---

## 2. The wire, for whoever builds a server

The frame is §10.1 and is implemented, with its processing order, in
`gateway/frame.py`. The JSON payloads below are what these two programs
actually exchange. Fields marked † are this implementation's choice where
the specification names the message but not its fields — they are
proposals, and RamSys should treat them as open until agreed.

**`0x01` HEARTBEAT** (G→S, every 15 s) — Appendix B.3:

```json
{"timestamp": "...", "queue_depth": 14,
 "pool_status": {"available_ids": 8, "low_water": true,
                 "active_batch_uuid": "...", "pool_epoch": 17,
                 "used_24h": 42, "pool_size": 50,
                 "low_water_mark": 10, "low_water_reason": "..."},
 "egm_status": {"online": true, "sas_version": "602",
                "meters_age_s": 3.1, "last_poll_ms": null, "headroom_pct": null},
 "disk_critical": false, "credit_meter": 12550,
 "maintenance": {"timer": "active", "timer_unit": "nimasas-db-maintain.timer",
                 "last_done_at": "2026-11-26T03:45:00+00:00",
                 "since_done_h": 14.9, "last_attempt_at": "...",
                 "last_attempt_outcome": "done"},
 "machine": {"id": 3, "started_at": "...", "ended_at": null,
             "reason": "machine_changed", "serial_number": "...",
             "asset_number": 246, "sas_version": "602"}}
```

`disk` gives the same disk as numbers, where `disk_critical` only
speaks under 32 MB free: `{"free_bytes", "total_bytes", "db_bytes"}`,
for the filesystem the gateway's database is on and the database file
with its journal. `null` if it could not be read. A server can then see
a gateway filling days ahead -- one cut off from it, for instance, which
prunes nothing, because a gateway only deletes rows the server has
confirmed.

Two more fields say what code the gateway is running: `release`, the
name in the `VERSION` file at the top of the installed tree, and
`release_digest`, one SHA-256 over every file in that tree (sorted
`name\0sha256\n` lines; Python's compiled files left out). Both are
`null` on a plain checkout. A server that kept a record of each release
it made can hold the digest against it. `python3 -m gateway.release
digest` prints the same digest at the box.

`machine` † is the open machine epoch: the cabinet the gateway is on now.
It is `null` until the poller has identified one.

`maintenance` † answers "is this gateway's database being looked after, and
if not, why not" — a question the link could not previously ask.

- `timer` — `"active"`, `"inactive"`, `"absent"`, or **`null`**. The four are
  distinct and a server must not merge them. `"absent"` is a *measurement*:
  systemd was asked and said the maintenance unit is not installed.
  **`null` means the question could not be put** (no systemd, a non-Linux
  host, the call failed), and treating it as `"absent"` would raise an alarm
  on every gateway that is merely hard to interrogate.
- `timer_unit` — which unit was asked about. A gateway with one database
  reports the default; a host with two reports whichever maintains *this*
  one.
- `last_done_at` / `since_done_h` — the last run that actually completed,
  from either scheduler. `null` on a gateway that has never been maintained,
  which on a newly commissioned unit is correct and on an old one is the
  thing to chase.
- `last_attempt_at` / `last_attempt_outcome` — the last run of any outcome,
  so a gateway that **defers** every run because a player is always on it
  (`"deferred"`) is distinguishable from one where nothing is scheduled at
  all.

**Why the pair matters.** A gateway can look entirely healthy — service up,
link up, events flowing — while its database grows without bound, because
nothing in the heartbeat used to report whether the job that bounds it was
ever scheduled. On 2026-11-26 exactly that was found on the lab gateway:
six days, no timer installed, 80 MB to 353 MB, and no signal anywhere. At
fleet scale "was the timer enabled on that one" is not answerable by
inspection, so the gateway now says.

Two further top-level fields †, not shown above:

- `db_instance_id` — the gateway database the `machine` epoch id counts
  in. A re-imaged gateway starts again from epoch 1, so an epoch id means
  nothing without it.
- `acked` — `{table: highest row id the server has acknowledged}`. This is
  how a server learns, with nobody telling it, that it has **lost** rows it
  once acknowledged, after being restored from a backup.
- `sas_link` † — what the poller last said about the **serial link**, with
  its own age. `null` when this gateway cannot tell you:

  ```json
  "sas_link": {"state": "reconnecting", "since": "2026-11-18T03:14:02+00:00",
               "for_s": 94.2, "said_s_ago": 1.1,
               "attempt": 4, "max_attempts": 10,
               "detail": "serial port lost; retrying in 30s"}
  ```

  `state` is `up`, `reconnecting` or `down` (`down` = the reconnect loop
  gave up). **Read it together with `said_s_ago`, never alone.**
  `egm_status.online` cannot answer this question: it is derived from how
  stale `meters_current` is, and a stale meter table has two causes needing
  opposite responses —

  | `state` | `said_s_ago` | reading |
  |---|---|---|
  | `up` | small | healthy |
  | `reconnecting` / `down` | small | **the cable** — send someone to the cabinet |
  | `up` | large | **the gateway** — the poller is gone; the state is its last word, not current |

  `since` survives a repeated state, so an outage can be aged from it.
  A gateway that has never written the gauge sends `null` rather than a
  default of `up`, which would be a guess about the one thing being asked.

The last four `pool_status` fields † are not in Appendix B.3 (amendment
A25, accepted 2026-11-12). `used_24h` is what a refill is sized from;
`pool_size` is what the gateway was last filled to and is `null`, not 0,
when no fill is recorded; `low_water_mark` is the number `low_water` was
compared against. A server that ignores them still works; a gateway that
omits them gets minimum-size refills.

`last_poll_ms` and `headroom_pct` are sent as `null`: the poller does not
yet record them anywhere the client can read. `meters_age_s` † is how the
client derives `online`.

**`0x02` PULL_INVITE** (S→G) —
`{"invite_id", "max_events", "pool_topup"?, "replay"?, "maintain"?}`.
`maintain` † is `{"prune_acked": bool, "require_zero_credits": bool,
"wait_for_zero_s"?: int, "repeat_min_freed_bytes"?: int}` (the booleans
default true and anything not a boolean is refused; the wait is 0 to
43200 seconds; the repeat threshold is bytes of file shrinkage, 0 = one
run) and is answered later
by an `ALERT` of kind `maintenance_done`, `_deferred`, `_waiting`,
`_failed` or `_refused`.
`pool_topup` is a signed batch, below. `replay` † is

```json
{"db_instance_id": "<uuid>", "after": {"machine_events": 4000, "ticket_out_history": 12}}
```

and asks the gateway to drain again every acknowledged row above the
given id in each named table. It is **by row id, never by time**: event
ids are arrival order within one collection path, so a cut by time
re-sends some rows twice and misses others. The gateway refuses a request
naming another database, ignores a table it does not drain, allows at
most three replays an hour that move rows, and records each one in
`link_replays`.

**`0x03` EVENT_BATCH** (G→S) †:

```json
{"invite_id": "inv_...", "db_instance_id": "<uuid>",
 "events": [{"table": "ticket_out_history", "id": 7, "row": {...}}]}
```

At most `max_events` rows or 64 KB. `row` is the table row as a JSON
object, minus `synced_at`. Each event also carries `epoch_id` †, and the
batch carries `epochs` †: the full machine-epoch objects those events
name, in the same shape as the heartbeat's `machine`. A server can
therefore place every row on a cabinet from the batch alone.

The batch also carries `sas_link` †, in the **same shape and from the same
source** as the heartbeat's field above (so a server that parses one parses
the other). A `PULL_INVITE` is the moment the server is about to act on
these rows, so the link state travels with the data it describes rather
than having to be correlated against a heartbeat from some other second.
**This matters most when `events` is empty**: a cable that is out means
there is nothing to drain, and an empty batch is otherwise
indistinguishable from a quiet floor.

It does **not** replace the heartbeat's copy. A pull only ever tells the
server what it thought to ask; a gateway that has stopped answering is the
case no pull reaches. Treat the heartbeat as the liveness signal and the
batch field as provenance for that batch.

**`0x04` ACK** (S→G) † — `{"acks": [{"db_instance_id", "table", "id"}]}`,
sent only after the rows are committed.

**`0x14` POOL_REPLACE** (S→G), and `pool_topup` — the same object:

```json
{"batch_uuid": "<uuid>", "pool_epoch": 18,
 "numbers": ["<18 digits>", "..."], "signature": "<128 hex chars>"}
```

The signature is Ed25519 over this byte layout (all integers big-endian),
**not** over the JSON:

```
client_id   2-byte length, then the ASCII bytes
pool_epoch  8 bytes
batch_uuid  16 bytes (the UUID's raw bytes)
count       4 bytes
numbers     each: 1-byte length, then ASCII digits, in the order sent
```

§7.3 names the first three and the numbers; the count † is added so a
truncated list is a different message. A number is 18 decimal digits: the
2-digit validation system ID, then 16. System ID `00` is refused in a pool
(Table 15.8a makes it a denial).

**`0x10` ROTATE_KEY** (S→G) † —
`{"rotation_id", "s_pub", "s_sig"}`, all hex: 16 random bytes, the
server's one-time X25519 public key (RFC 7748, raw, 32 bytes), and an
Ed25519 signature by the pool-signing key over
`"NIMASAS-ROTATE-v1\0" ‖ len(client_id) ‖ client_id ‖ rotation_id ‖ s_pub`
(`len` is one byte). **It never carries key material.** The message
starts with `N`; a pool signature covers a message starting with a zero
byte, so one cannot be passed off as the other.

**`0x16` ROTATE_ACK** (G→S) † — `{"rotation_id", "g_pub"}`, sent under
the current key only after the derived key is on the gateway's disk.
The 2026-11-10 design numbered this `0x15`, which `AFT_TRANSFER` took.

**`0x17` ROTATE_CONFIRM** (S→G) † — `{}`. Its content is its signature:
it is the first frame under the new key.

Both ends compute `shared = X25519(own private, other's public)`, refuse
an all-zero result, and derive
`new = HKDF-SHA256(salt = current key, ikm = shared, info = the signed
message ‖ g_pub, length = 32)` (RFC 5869). While a derived key waits,
each end accepts frames under either key and signs with the old one
until it has verified a frame from the other under the new one; the
server begins signing with the new key as soon as it has derived it.
A repeated `ROTATE_KEY` with the same `rotation_id` is answered with the
same `ROTATE_ACK` and derives nothing.

**`0x18` UPDATE_OFFER** (S→G) † —
`{"version", "size", "sha256", "signature", "now", "wait_for_zero_s"}`.
The signature is Ed25519, by the pool-signing key, over
`"NIMASAS-RELEASE-v1\0" ‖ len(version) ‖ version ‖ size (8 bytes, big
endian) ‖ sha256 (32 bytes)`. It covers a statement about the archive,
not the archive, so it can be checked before anything is fetched.

**`0x19` UPDATE_WANT** (G→S) † — `{"version", "offset"}`. The gateway
asks for each piece, so it sets the pace.

**`0x1A` UPDATE_DATA** (S→G) † — `{"version", "offset", "data"}`, `data`
being base64 of at most 48 KiB. A piece for any offset but the one asked
for is ignored.

**`0x1B` RESTART** (S→G) † — `{"services": [...]}`, each of `"poller"`
and `"client"`. Never a unit name and never a command.

**`0x1C` GAMING_DAY** (S→G) † — `{"day": 12, "closed_at": "..."}`. The
gaming day has been closed on the server. The gateway closes no session.
The client records the day number in `session_inbox` (a local table,
never drained; one row per day however often the message is repeated),
and the poller's next cycle writes a `split` session row, which starts a
new segment, if a session is open. With none open it writes nothing. A
note that reaches the poller more than 60 s after the client received it
is not acted on, because the row would mark the wrong moment.

`"late": true` means the server is telling a gateway that was not
connected at the close. The gateway records the day and `closed_at` and
writes no row: the server is the authority on when the day ended and
divides the sessions itself. The gateway never compares its clock with
`closed_at`.

A `PULL_INVITE` may carry `"session_params"`:
`{"timer_out_s", "timer_out_high_s", "threshold_out_cents",
"parked_timer_s", "version"}`. The client stores it when the version is
new; the poller uses it from its next cycle and stamps the version on
every session row it decides. A value of the wrong type or below zero is
ignored for that one name.

A `PULL_INVITE` may carry `"time_sync"`:
`{"server_now": "...", "max_slew_s": 60.0, "force": false}`. The server
is the time authority and sends this about once a day. The gateway
compares `server_now` with its own clock on receipt: under 0.2 s it does
nothing; up to `max_slew_s` it slews its clock (no jump, never
backwards); beyond that it leaves the clock alone and sends an ALERT,
unless `force` is true, when it steps. Each outcome is one row in
`clock_adjustments` (`at, server_now, offset_s, action, detail`), which
drains. Setting the clock needs CAP_SYS_TIME on the client process.

The archive is a gzip tar of regular files under one folder,
`nimasas-<version>/`, containing a `VERSION` file that says the same. A
gateway refuses, before writing anything, an archive with an absolute
path, a `..`, a link of either kind or a device.

**`0x20` VALIDATION_QUERY** (G→S) † —
`{"query_id", "validation_number", "parsing_code", "reported_amount_cents", "asked_at"}`

**`0x21` VALIDATION_RESPONSE** (S→G) †:

```json
{"query_id": 12, "decision": "allow", "transfer_code": 0,
 "amount_cents": 2500, "restricted_expiration": 0, "pool_id": 0,
 "reason": "Open"}
```

`transfer_code` is the byte the poller puts in LP `0x71` (SAS Table
15.12a): `0x00`–`0x02` with `allow`, `0x80`–`0x88` with `reject`. The
poller refuses any other pairing with `0x80`. The **server** chooses the
code (§9.4); the stand-in's choices are:

| situation | code | why |
|---|---|---|
| Expired | `0x85` | the customer can act on it |
| detail not yet drained, or WfA | `0x86` | "try again" |
| amount disagrees with the ledger | `0x87` | |
| Pending, Redeemed, Paid, VOID, cage-only, unknown number, locked | `0x80` | §9.4: refuse neutrally. `0x84` "already redeemed" and `0x82` "not in system" are never sent |

`reason` carries the specific cause for the log.

**`0x22` REDEMPTION_RESULT** (G→S) † —
`{"query_id", "validation_number", "machine_status", "completed_at", "gateway_outcome"}`.
`machine_status` is LP `0x71`/`FF`'s answer after exception `0x68`; its
top three bits are the category (Table 15.12d): `000` redeemed, `1xx`
rejected. Sent only for a completed cycle.

**`0x07` ALERT** (G→S) † — `{"timestamp", "kind", "detail"}`.

One `kind` is worth naming here because a server should act on it rather
than merely file it: **`sas_link_down`**, raised when the poller has used
all ten reconnect attempts and exited, i.e. when `sas_link.state` becomes
`down`. It is raised **once per outage**, keyed on the gauge's `since`, so
it does not repeat while the link stays down — and a link that recovers and
then gives up again carries a new `since` and is a new alert. `reconnecting`
never alerts: ten attempts take about 3.3 minutes, and a badly seated cable
could otherwise flap all night.

**A server must not treat the absence of this alert as a healthy link.** It
is raised only for the give-up, and only while this gateway can reach the
server. The two conditions a server has to derive from `sas_link` itself
are unchanged: `state` `down` or `reconnecting`, and — the case nothing can
alert on, because the process that would raise it is the one that died —
`state: up` with a large `said_s_ago`.

**`0x15` AFT_TRANSFER** (S→G) † — not in §10.2; added for the lab.

```json
{"transfer_id": "...", "cashable_cents": 1919, "restricted_cents": 0,
 "nonrestricted_cents": 0, "pool_id": 0, "expiration": 0}
```

The client does not touch the cabinet: it writes a `host_requests` row
and the poller performs or refuses the transfer between exchanges. The
poller refuses unless it was started with `--allow-server-aft`.

---

## 3. Where this stands against the specification

Built and tested here: §7.2 batch acceptance, §7.3 signature
verification, §7.4 replacement, §9.1 the ticket-in sequence, §9.2 backoff
and cap, §10.1–§10.4 frame, authentication, replay protection, heartbeat
and drain, the `counters` table and `db_instance_id` (§6.2, B.2), §6.4
pruning of acknowledged rows (`examples/db_maintain.py`), and — beyond the
specification — pool sizing per gateway, rotation at 35 hours, the
row replay after a server restore, and machine identity per drained row.

Also built: §10.5 key rotation, by exchange (`ROTATE_KEY`, above).

Not built: §8.1 TITO disable and re-enable; §8.2–§8.3 orphan matching and
the fast-path gate; §10.5 revocation as a message; §10.6 rate limits
and the alert ladder beyond a per-connection failure count; §10.7
on-demand reads over the link (the `host_requests` table still serves
them locally); number-level pool revocation (a rotation here retires the
whole pool); recovery of pool issuance after a restore; everything
in §11.3–§12 beyond the ticket-in answer table and the lease.
