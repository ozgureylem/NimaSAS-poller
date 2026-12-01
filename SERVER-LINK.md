# The server link, and a server to test it against

The Linux migration specification (V2) divides the gateway into two
processes (§4.3): the **poller**, which owns the serial port, and the
**gateway client**, which owns the connection to the server. Until now
this repository held only the first. This document covers the second, the
change in the poller that lets a server answer ticket-in, and a
**stand-in server** that runs on a laptop so the whole path can be tested
before RamSys has built the real one.

| | what | where | runs on |
|---|---|---|---|
| 1 | gateway client | `python3 -m gateway.client` | the gateway (Linux) |
| 2 | ticket-in asked of the server | `sql_poll_logger.py --server-ticket-authority` | the gateway |
| 3 | server stand-in | `python -m gateway.service` | a laptop or server (Windows or Linux) |

**Read this first: what the stand-in is and is not.**

- It speaks the §10 wire contract exactly: the frame, the HMAC, the
  sequence rule, the message types, signed pool batches. A real gateway
  service must interoperate with the same gateway client.
- It applies §12.2's ticket rules: the answer table, the lease, *Redeemed
  only on positive completion*.
- It is **not the CMS**. Its database is one SQLite file (nothing to
  install — SQLite is part of Python). It **mints its own validation
  numbers at random**; the real service uses RamSys's existing scheme
  (§11.2). Numbers it issues are lab numbers.
- It does not implement `ON_DEMAND_PULL`, `REVOKE`, `DISABLE` or
  `ENABLE`. The gateway client answers each of those with an `ALERT`
  saying so. `ROTATE_KEY` is implemented (§1.3a).

Nothing here changes a gateway that is not asked to use it. Without
`--server-ticket-authority` the poller behaves exactly as before, and the
poller still never imports the `gateway` package.

---

## 1. The laptop (Windows 10 or Windows Server)

### 1.1 Python

The stand-in needs **Python 3.10 or newer** and nothing else — no
packages, no database server, no compiler.

**Python 3.4 will not run it**, and that is not fixable from this side:
3.4 predates f-strings, `async`/`await` and most of what this code is
written in, reached end of life in 2019, and its `pip` can no longer talk
to the package index. A new Python installs **alongside** an old one and
does not disturb it:

1. Download the current Windows installer (64-bit) from python.org.
2. Choose *Customize installation* and set the location to, for example,
   `D:\Python313`. Leave **"Add python.exe to PATH" unticked** so that
   whatever uses the 2023 install keeps finding it.
3. Check it, using the full path so there is no doubt which one ran:

```
D:\Python313\python.exe --version
```

Every command below is written as `python`. On this laptop that means
`D:\Python313\python.exe`.

### 1.2 The code

Either `git clone` this repository, or on GitHub use *Code → Download
ZIP* and unpack it. The stand-in needs only the `gateway/` folder, so
copying that one folder to the laptop is enough. Open a terminal **in the folder that
contains `gateway`** — the commands use `-m`, which looks for the `gateway` package
in the current directory.

### 1.3 Create the stand-in and commission the gateway

```
python -m gateway.service init
```

Creates `cms_standin.sqlite3` and, beside it,
`cms_standin.pool-signing.key` — the Ed25519 private key that signs pool
batches (§7.3). It prints the matching public key.

Find the laptop's address on the network the gateway is on (`ipconfig`),
then:

```
python -m gateway.service commission LAB-001 --server-host 192.168.1.50
```

`LAB-001` is the gateway's `client_id` (§1: the stable identity of a
floor position). The command mints that gateway's HMAC key and prints
**one line to run on the gateway**. That line contains the key. It is a
secret: paste it into your SSH session to the gateway and nowhere else.

Running `commission` again for the same `client_id` mints a new key,
kills the old one and resets both sequence counters (§10.3, §10.5).

### 1.3a The typed key is replaced at once, and is never sent

The key `commission` prints is **provisional**. A person reads it and
types it, so it is treated as exposed from the moment it appears:

- it is good for **30 minutes**, and unused after that it is no key;
- under it the server gives the gateway **nothing**: no pool, no drain,
  no ticket answered, until it has been replaced;
- on the gateway's **first connection** the two ends agree a new key and
  the typed one stops working. This takes a fraction of a second and
  needs nobody. The server's `serve` window shows a `key_rotated` alert,
  and the gateway's pool arrives immediately after it.

The new key is **never sent**. The link is signed, not encrypted, so a
key sent over it would be readable by anyone listening. Each end makes a
one-time key pair and sends only the public half; each combines its own
private half with the other's public half and arrives at the same
secret, which is mixed with the typed key to give the new one. The
server signs its public half with the pool-signing key, so someone who
saw the typed key and sits in the path still cannot substitute their
own.

| Someone who… | learns the new key? |
|---|---|
| listens on the network and does not know the typed key | no |
| saw the typed key, with no access to the network | no |
| saw the typed key **and** recorded the whole exchange | no |
| knows the typed key and sits in the path | no — the signature fails and the gateway does not answer |
| holds the pool-signing key, the typed key, and the path | yes |
| controls the server | yes |

Each end keeps the old key until it has seen the other use the new one,
so a lost message strands nobody: the server repeats its offer, the
gateway repeats the same answer, and a derived key the gateway never
uses is given up after two minutes and the exchange begun again. The
gateway writes the new key to disk before it answers.

A key that is **working but should no longer be trusted** (it was seen,
or it is old) can be replaced the same way from the server, with nothing
typed anywhere:

```
python -m gateway.service rotate-key LAB-001
```

A key that was **removed** cannot be rotated, because the gateway cannot
connect to be asked. That gateway is commissioned again, with a typed
key over SSH.

`status` shows `KEY: PROVISIONAL` while a typed key is still current,
and says so if it expired unused.

**Both ends must be recent enough.** A gateway client from before
2026-11-30 does not know the exchange: commissioned by a current server
it connects, is offered the exchange, never answers, and is given
nothing. Update the gateway before commissioning it.

**Size the initial pool before the first `serve`.** A gateway's first
pool is 50 numbers unless you say otherwise, and it is set per gateway.
After that the pool follows what the machine uses (§2.2). To change the
initial size without recommissioning:

```
python -m gateway.service pool-size LAB-001 200
```

Run it with no number to see the current value. If the gateway already
holds a pool, the new size applies at the next rotation, or immediately
with `replace-pool`. The limit is 500, which is the most one batch can
carry; it is not a cap on the pool, which top-ups can grow past it.

### 1.4 Let the gateway in, and start

Windows Firewall blocks inbound connections by default. In an
**administrator** PowerShell, allowing only the gateway's address:

```
netsh advfirewall firewall add rule name="NimaSAS gateway service" dir=in action=allow protocol=TCP localport=5020 remoteip=192.168.1.60
```

**This step is already written down and still cost an evening on
2026-11-30**, so here is what skipping it looks like from the gateway —
because nothing about it points at a firewall:

```
link down: TimeoutError: timed out; retrying in 15s
```

for ever, with the backoff climbing 1s, 2s, 4s, 8s, 15s, which reads as
intermittent rather than absolute. There is no authentication error and
no refused connection, because a blocked port is silence, not a refusal.
Settle it from the gateway in one line before suspecting anything else
— it needs no tools and no client:

```
timeout 3 bash -c 'cat < /dev/null > /dev/tcp/192.168.1.50/5020' && echo OPEN || echo unreachable
```

`unreachable` while the service window says it is listening means the
firewall or a subnet mismatch, in that order of likelihood. Compare
`ip -4 addr show` on the gateway with the laptop's IPv4 address: on the
same `/24` it is the firewall.

Then:

```
python -m gateway.service serve
```

It listens on TCP 5020 and logs every connection, pool batch, ticket
decision and alert. Leave it running. In a second terminal, at any time:

```
python -m gateway.service status
```

**The link is plaintext by design** (§10.3): authenticated, not
encrypted. That is the specification's choice for a switch-isolated floor
segment. On an office network, anyone on that network can read meter
values and validation numbers off the wire. Use an isolated segment, or a
cable.

---

## 2. The gateway

Update the checkout, then run the line the laptop printed, **with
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

**What happens the moment it connects — read before you start it.** The
stand-in has never issued this gateway a number, so every `available`
number in its pool (from `--seed-validation-pool`, or inserted by hand)
is one no ticket table knows. The stand-in therefore sends a
`POOL_REPLACE`: those rows become `revoked` (kept, never deleted) and 50
signed, server-issued numbers take their place. `assigned` rows — printed
tickets — are not touched.

A database that has never been drained holds its whole history as
undrained rows. The ticket tables go first, but `machine_events` from
weeks of soaks will follow, 25 rows at a time. To send only what the
ticket test needs:

```
python3 -m gateway.client run --db gateway.sqlite3 --drain-tables ticket_out_history,ticket_in_events,ticket_in_completions,handpay_queue
```

### 2.1 Ticket-in from the server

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

### 2.2 What the server does to the pool on its own

Three things, from the validation-pool spec change of 2026-11-12
(`docs/project/VALIDATION-POOL-RULES-SPEC-CHANGE.md`, private repository):

| when | what | size |
|---|---|---|
| first contact | `POOL_REPLACE`: whatever the gateway held is revoked | that gateway's `pool-size` |
| the heartbeat carries `low_water` | a top-up, on that same beat | `max(15, used_24h)`, at most 500 in one batch |
| the oldest live numbers reach **35 h** | `POOL_REPLACE` (a rotation) | `max(15, used_24h)`, the same as a refill |

`used_24h` is the gateway's own count of numbers assigned in the last 24
hours — printed or not — and travels in the heartbeat. The server cannot
count it: the pool table is never drained, and the ticket history holds
only tickets that printed.

**What the machine uses decides the size of its pool.** `pool-size` is
the *initial* pool only: a gateway's first, and what a manual
`replace-pool` issues. Every rotation and every refill after that is
`max(15, used_24h)`. A quiet machine printing five tickets a day settles
at 15 to 25 numbers; a busy one printing 300 settles at about 375. Until
2026-12-01 a rotation issued the full initial pool again, so a quiet
machine was handed fifty numbers every 35 hours to print five tickets.

The rotation is checked every five minutes. A gateway that is offline
when its pool passes **36 h** raises a `rotation_missed` alert, once an
hour, until it comes back or is retired (§2.10). The one-hour gap
between 35 and 36 is deliberate and depends on that five-minute check.

**A number in a pool is not money.** It makes a ticket *recognisable*.
What makes it *redeemable* is the printed-ticket record read from the
machine and delivered to the server. A ticket whose number the server
issued, but for which no such record has arrived, is answered "try
again" and never "allow", however long the gateway has been offline.

**A rotation here retires the whole unassigned pool**, which is more
than the spec change's rule 4 asks for. Rule 4 revokes only the stale
numbers; that needs a number-level revoke covered by the signature,
which is not built. The consequence is small now that the refill
follows consumption: a top-up from an hour ago is retired with the rest.

### 2.3 One gateway, several machines

The specification commissions a gateway to one floor position. The lab
carries one gateway from cabinet to cabinet, so every row it drains
arrives under the same `client_id`. The server keeps them apart by
**machine epoch**: the poller's own record of each cabinet it found
itself on, with the SAS serial number and asset number it read there.

Nothing needs doing on the gateway when you move it **between cabinets
the server already knows** (§2.7); a gateway that reports a cabinet not
on the server's list has its key removed. The poller notices the new
identity when it re-interrogates the cabinet and opens a new machine
epoch; the client sends that with its next drain and names the current
machine in every heartbeat. On the laptop:

```
python -m gateway.service machines
```

lists every cabinet each gateway has been on, when, and how many rows
came from each. `status` shows the machine a gateway is on now and groups
ingested rows by machine. A ticket records the machine it **printed** at
and, once redeemed, the machine it was redeemed at.

Rows that reached the server before the gateway reported machines have
none. Once the updated client has drained once:

```
python -m gateway.service attribute
```

places them from their own timestamps. It says how many it could not
place and why; those stay unknown rather than being guessed.

Three things to know:

- **The name is shown, never used to decide.** Serial and asset are both
  typed in by a technician, the asset is not unique on the floor, and a
  RAM clear blanks both. So the server separates one cabinet from another
  only by the boundary the poller drew (`machine_changed` versus
  `ram_clear` and the rest), and reads the name off the epoch each time.
  A cabinet cleared and named an hour later carries that name for the
  rows recorded while it had none; a cabinet nobody named is listed as
  "unnamed cabinet" and is still kept apart from every other.
- **Rows without their own epoch are placed by time**, and there is a soft
  edge of a few seconds at a move: an event the new cabinet had queued,
  recorded just before the poller finished identifying it, lands on the
  old machine.
- **The validation pool moves with the gateway.** Numbers issued to
  `LAB-001` print at whichever cabinet it is plugged into. Each ticket
  records where, and a `machine_changed` alert marks each move. A move is
  an unassign-then-assign with a fresh key (§10.5) in the specification.
  The server enforces that only for a cabinet it does not know (§2.7).

### 2.4 A server restored from a backup

The gateway keeps drained rows after the server acknowledges them — 72
hours for `machine_events`, 30 days for the other drained tables — so
that it is the server's backup of last resort. Three things make that
real, and none needs an operator:

1. **The server notices.** Each heartbeat carries `acked`. A server that
   holds fewer rows than it acknowledged raises `rows_lost_on_server` and
   sends a `replay` on its next invitation; the rows drain again and land
   on the same keys.
2. **The server can be heard.** A restored database brings back an old
   send-sequence counter, below what the gateway has already accepted, and
   every frame would be rejected as a replay. So the service moves each
   gateway's send sequence up to the clock (milliseconds since 1970) when
   it starts. A real gateway service needs the same or an equivalent.
3. **Unknown pool numbers are retired.** If the backup predates a pool
   batch, the server has no record of issuing those numbers. It raises
   `pool_issuance_lost` and replaces the gateway's pool, so nothing more
   prints from numbers it cannot honour.

**What a restore does not recover:** tickets *already printed* from a
batch the backup predates. They arrive by replay, raise
`ticket_number_not_issued`, and are refused at ticket-in until an operator
adds them with `add-ticket`. Closing that needs the gateway to keep each
signed batch it accepts, so it can present it again; that is not built.
A real service should back up its issued-number table at least as often
as it issues.

`meters_history` drains like any other table but is **not pruned** on the
gateway: that guard is deliberately still in place.

### 2.5 What the server watches for by itself

Two things a headless gateway cannot usefully report about itself:

**A stalled drain.** If a gateway's heartbeat reports rows waiting and the
server has received none from it for five minutes, the server raises
`drain_stalled`, once per episode. A backlog that is being worked through
is not a stall, however large; neither is a gateway that has only just
reconnected. This matters because the gateway prunes on the server's
acknowledgement: while a drain is stalled those rows exist only on the
gateway, and the gateway itself no longer warns about undelivered rows
until they are about a month old.

**Whether the cabinet is being polled, and if not, why.** `status` prints
one line per gateway from two signals read together:

| `status` says | meaning |
|---|---|
| `serial link: UP for 3.2 h` | polling normally |
| `RECONNECTING for 95s, attempt 4 of 10` | the poller is alive and cannot open the port: a cable or adapter |
| `DOWN for 2.0 h` | the poller gave up reopening the port; nothing is polling |
| `port reported OPEN, but no meter row for 25 min` | the poller has stopped or hung, **or** the line is not carrying long polls (cable, signal ground). The server cannot tell which |

The last line is the reason both signals are needed. The poller writes its
link state only when it changes, so a poller that dies leaves "up" behind
it; what exposes it is the meters going stale. **So does a line that has
stopped carrying long polls** while the port stays open: on 2026-11-29 a
gateway whose serial line had lost its earth reference showed exactly
this, and the line used to read "not a cable fault". The server sees an
open port and no meter, and cannot tell a stopped poller from a dead
line; the status now says both. The gateway also sends an `ALERT` of kind
`sas_link_down`, once per outage, when the poller gives up.

### 2.6 Maintenance on the server's say-so

The gateway prunes and reclaims on its own timer (03:45 and 15:45). Each
of those cycles repeats the 120-second run straight away, up to ten
times, for as long as a run returns at least 7 MB, then stops until the
next cycle; every repeat checks the zero-credit gate again. The server
can also ask for a run now:

```
python -m gateway.service --db <stand-in db> maintain LAB-001
```

`serve` must be running; it delivers the request within a second, or when
the gateway next connects. The gateway client starts
`examples/db_maintain.py run --prune-acked --require-zero-credits` on its
own database as a separate process (so ticket-in questions keep flowing
while it runs) and reports the outcome as an alert, visible in the `serve`
window and under ALERTS in `status`:

| Alert | Meaning |
|---|---|
| `maintenance_done` | it ran; the detail says what was pruned and reclaimed |
| `maintenance_deferred` | the machine held credits, or no fresh credit figure was available; **nothing was deleted** |
| `maintenance_waiting` | only with `--wait-for-zero`: deferred for now, and the gateway is holding the request |
| `maintenance_failed` | the tool exited with an error, or hung and was killed after 300 s |
| `maintenance_refused` | the gateway would not start it: one already running, more than six in an hour, or a malformed request |

Four options, and they are the whole of what a server can choose:

| Option | Effect |
|---|---|
| `--no-prune` | reclaim free pages only; delete nothing |
| `--ignore-credits` | run even while the machine holds credits |
| `--wait-for-zero MINUTES` | if deferred, hold the request up to this long (720 at most) and run it when credits reach zero |
| `--repeat-min-freed-mb MB` | run again, up to ten times, until a run shrinks the database file by less than this |

**Without `--wait-for-zero` a deferred request is over.** Credits reaching
zero afterwards start nothing; the next run is the timer's, or the next
request. With it, the gateway answers `maintenance_waiting` once, looks at
the credit figure every two seconds, and starts the run by itself — at
most one start every 30 seconds — then answers `maintenance_done`. If the
time runs out first it answers `maintenance_deferred`. A second request is
refused while one is waiting. The wait is held in the client's memory: if
the client restarts, the request is dropped and must be sent again.

A run that starts the moment credits reach zero starts just after a
cashout, which is when the next player may sit down. That is why waiting
is asked for and not the default.

**`--repeat-min-freed-mb`** exists because one run is limited to 120 seconds,
and space comes back slowly: on the lab gateway two runs returned 8.6 and
8.5 MB each with about 50 MB still free. With `--repeat-min-freed-mb 7` the
gateway starts the tool again five seconds after each run for as long as
the file shrank by at least 7 MB, ten runs at most, and sends **one**
`maintenance_done` at the end with the total and each run's figure. Each
run is a fresh start of the tool, so **each one passes the zero-credit
gate again**. If credits appear part-way: with `--wait-for-zero` the
series holds and carries on at zero; without it the series ends and what
was already returned is reported as done, "stopped early".

```
python -m gateway.service --db <stand-in db> maintain LAB-001 --wait-for-zero 30 --repeat-min-freed-mb 7
```

`--ignore-credits` is for a lab. The gate exists because a cashout that
arrives while the database is busy can run out its ten seconds and become
a handpay.

What the server cannot do: name a database or a path, change a retention
period, or start the one-time `enable-auto-vacuum` conversion. The gateway
builds the command line itself from fixed parts. Pruning still deletes
only rows the server has acknowledged and whose retention has passed
**since that acknowledgement**, so a request cannot remove anything the
timer would not have removed.

### 2.7 Moving a gateway, and two gateways on one cabinet

The server keeps a list of **the machines on this floor**, by SAS serial
number, and judges a gateway that turns up on a different cabinet by it:

| A known gateway reports… | Result |
|---|---|
| a cabinet **on the list** | `machine_changed`, **key kept**, rows from here filed under the new cabinet |
| a cabinet **not on the list** | `machine_changed`, **key removed** (`key_revoked`), connection closed |

A gateway moved or swapped between cabinets of the floor is ordinary
work and needs nothing done. A known gateway reporting a cabinet nobody
put on this floor may be a stolen one that has not been missed yet.

A cabinet gets onto the list in three ways, each an act by a person:

| How | When |
|---|---|
| a gateway is **commissioned** and reports it | the first serial it reports under a new key |
| `expect-move` | one move to an unlisted cabinet, authorised beforehand (below) |
| `known-machines --add SERIAL` | by hand, before anything is carried there |

```
python -m gateway.service --db <stand-in db> known-machines
python -m gateway.service --db <stand-in db> known-machines --add 000123456
python -m gateway.service --db <stand-in db> known-machines --remove 000123456
```

The list is **not** built from what gateways report as they go. A
gateway's machine history also arrives in its event batches, and a list
read from those would let a stolen gateway make its own cabinet "known"
by reporting it. A server database that predates the list starts with
every cabinet already in its records.

What is and is not a move:

| What happens | Result |
|---|---|
| RAM clear; the serial reads blank for a while | nothing: a blank serial is never evidence, and never a known machine |
| The same serial is entered again after a clear | nothing |
| A **different, unlisted** serial after a clear | key removed: it cannot be told from a gateway carried elsewhere during the blank |
| The asset number is changed on the same cabinet | nothing: the serial is what counts |
| The gateway's database is rebuilt, same cabinet | `gateway_database_changed`, key kept |
| The gateway reports an unlisted cabinet but calls it a RAM clear | key removed: the server compares serials itself and does not take the gateway's word for the reason |

A gateway whose key was removed comes back by being commissioned again,
on the cabinet it is to serve:

```
python -m gateway.service --db <stand-in db> commission LAB-001 --server-host <this server>
```

and running the line it prints on that gateway. Its records, and the
tickets it printed elsewhere, are untouched. Until then it prints
tickets from its pool but has no server, so ticket-in is refused.

One limit: the server learns of a move from a heartbeat, and those come
every 15 seconds. A gateway on an unlisted cabinet can be served for up
to that long before it is expelled.

**A move to an unlisted cabinet that you know is coming** can be
authorised from the server, which saves commissioning at the gateway:

```
python -m gateway.service --db <stand-in db> expect-move LAB-001
```

For the next 30 minutes (`--minutes N`, 240 at most) that gateway may
report **one** unlisted cabinet and keep its key. The move is recorded
as `machine_move_authorised`, the cabinet joins the list, and the
authorisation is used up. Unused, it lapses. `--cancel` withdraws it and
`status` shows it while it stands. A move to a **listed** cabinet does
not use it up, and neither does a RAM clear. A gateway whose key is
already removed cannot be authorised; commission it. `serve` does not
need restarting to see an authorisation or a change to the list.

A dead gateway is replaced by commissioning the **same ID** again. That
mints a new key, the old one stops working at once, and the new gateway
is sent a fresh pool on first contact. Tickets the old gateway printed
but had not yet reported are recovered from the machine: reading the
cabinet's own ticket history is among the first things a poller does.

Two gateways on one cabinet at the same time is the one thing that is
never tolerated:

| Alert | Meaning |
|---|---|
| `machine_claimed_twice` | two **connected** gateways each report a machine that is **answering**, with the same serial number |
| `key_revoked` | one per gateway: its key was removed |

A cabinet has one host on its SAS line, so this is never a swap in
progress: one of the two is not on the machine it names. Both hold a
valid key, so it is a cloned or stolen gateway or a replayed identity.

**Both keys are removed immediately and both connections are closed.**
The server cannot tell which of the two is honest, so it keeps neither.
Nothing either one sends is accepted afterwards. `status` shows
`!! KEY REMOVED` with the reason on each.

To bring the right one back: find which gateway is physically on that
cabinet, commission its ID again on the server, and run the printed
line on that gateway. The other stays without a key. Every record
either gateway ever sent is kept.

What this costs, knowingly: the gateway on the real cabinet has no
server until a person commissions it again. It goes on printing tickets
from its pool; ticket-in, which the server authorises, is refused
meanwhile. One stolen key can therefore take one honest gateway offline
with it, once, since the stolen key dies in the same act.

Two things keep an ordinary swap from triggering it. A gateway that has
been unplugged still *names* its old cabinet, and goes on reporting it
"online" for up to two minutes, so the server does not act on the name:
the two are only **suspected** until each has had a fresh meter reading
from that cabinet since the conflict was first seen. An unplugged
gateway never gets one, and its claim lapses. Two gateways really on one
cabinet are both proven within a heartbeat or two, typically well under
a minute. And a cleared cabinet reporting
a blank or all-zero serial claims nothing either, or every cleared
cabinet would be "the same machine". Two real cabinets that share a
serial number **would** trigger it, every time; there is no exception
list yet.

### 2.8 Updating a gateway's code from the server

A gateway has no internet access. The server has, so the server is where
a release comes from, and it sends it over the link the gateway already
has. Nothing is fetched from anywhere else, and no new port is opened.

**1. Give the server a release.** Point it at a checkout of the
gateway's code (the public repository), and it packs, names and signs it:

```
python -m gateway.service --db <stand-in db> release add C:\path\to\NimaSAS-poller
python -m gateway.service --db <stand-in db> release list
```

The name is the date and the start of the archive's hash unless you give
`--version`. A name means one set of bytes for ever; adding different
contents under a name already held is refused.

**2. Tell one gateway to move to it.**

```
python -m gateway.service --db <stand-in db> update LAB-001 2026.12.01-ab12cd3
```

What happens, and the alert each step raises:

| Step | Alert |
|---|---|
| the gateway checks the server's signature on the offer, **before it downloads anything** | `update_refused` if it fails |
| it asks for the release a piece at a time, and resumes where it stopped if the link drops | `update_staged` when it has all of it and the hash matches |
| it waits for the machine to hold **no credits** (30 minutes unless `--wait-for-zero N`) | `update_waiting`, then `update_deferred` if the machine never empties; the release is kept and not fetched again |
| a root-owned step on the gateway checks the signature and hash **again**, unpacks the release, lets it install itself, and restarts the poller and the client | |
| twenty seconds later it asks whether both are still running | `update_done` with the version now running, or `update_failed` after going **back to the previous release** |

`--now` skips the wait. It restarts the poller whatever the machine is
doing, so a cashout in progress may become a handpay; it is for a
gateway whose poller is misbehaving anyway.

`status` shows the release each gateway is running, and `release list`
shows which gateways are on which. **Update one gateway and watch it
before the rest.**

To go back, name the earlier release: it is still on the gateway's disk
and is switched to without being sent again.

**Why there are two checks.** The gateway client is an ordinary,
sandboxed process facing the network; it cannot write outside its data
directory and cannot install anything. It leaves the archive and a
one-line request there. The step that can install
(`nimasas-release-apply.service`, started by its `.path` unit) runs as
root, takes nothing from the request but the version name, and verifies
the server's signature itself, against a copy of the server's public key
it pinned in `/etc/nimasas` the first time. A client that had been taken
over could ask for an update; it could not get code installed that the
server did not sign.

**The signing key is the server's pool-signing key**, the one whose
public half every gateway already holds. Whoever holds it can issue
validation numbers, replace gateway keys, and now replace gateway code.
That is one key and one authority, by decision; protect the file
accordingly.

**What it needs on the gateway.** The image layout and the watcher that
`deploy/install_gateway.py install` sets up. A gateway installed before
2026-12-01, or by hand from a checkout, has no watcher: it fetches the
release, asks, and after two minutes reports `update_failed` saying that
nothing picked the request up. Run the installer on it once, by hand,
and every later update can come from the server.

### 2.9 Restarting a gateway's services from the server

```
python -m gateway.service --db <stand-in db> restart LAB-001
python -m gateway.service --db <stand-in db> restart LAB-001 client
python -m gateway.service --db <stand-in db> restart LAB-001 both
```

With nothing named it restarts the **poller**, which is what usually
needs it. It happens **at once**, whatever the machine is doing: a
restart is asked for because the poller is misbehaving, and a poller in
that state cannot be trusted about credits, so nothing waits on them. A
cashout in progress at that moment may become a handpay.

About ten seconds later the gateway reports:

| Alert | Meaning |
|---|---|
| `restart_done` | restarted, and still running ten seconds on |
| `restart_failed` | restarted and did not stay up (`journalctl -u <unit>` on the gateway says why), or nothing on the gateway picked the request up |
| `restart_refused` | the service is not enabled on that gateway, or the installer was busy with an update |

When the client is among the services named, the gateway disconnects
and reconnects in between, and the report comes from the client that
started in its place.

**It works the same way an update does.** The client writes a request
naming `poller` and/or `client`; the root-owned step
(`nimasas-release-apply`) turns those two words into unit names from its
own table and restarts them. The request never carries a unit name or a
command, and the step will not *start* a service that was never enabled.

**What it cannot do** is reach a gateway whose client is not connected:
the request travels through the client. A gateway that is off the
network, or whose client has died, is brought back by systemd on the
gateway itself (both units restart on failure) or by a person. If
`status` does not show that gateway as seen seconds ago, the command
waits in the queue until it returns.

It needs the same things on the gateway as an update (§2.8): the image
layout, the watcher, and a release from 2026-12-01 or later. An older
release answers `update_refused: unreadable request`.

### 2.10 Taking a gateway out of service

A gateway that is offline keeps being reported: `rotation_missed` every
hour, `SILENT` in `recovery-status`. That is right for a gateway that
should be there. For one that is gone and staying gone:

```
python -m gateway.service --db <stand-in db> retire LAB-001 --reason "replaced by LAB-014"
```

| After `retire` | |
|---|---|
| alerts about it | stop |
| its key | removed; the box cannot rejoin by being plugged in |
| `recovery-status` | does not wait for it, and names it every time, with any money rows it had not delivered |
| `status` | lists it apart, under RETIRED GATEWAYS, with the reason |
| everything it sent | kept |
| tickets it printed **and reported** | redeemed as before |
| a number from its pool with no ticket record | still recognised, still refused |

`commission` brings it back and clears the retirement.

**Do not retire a gateway that is still on a machine.** It would go on
printing tickets from its pool with no way to report them, and each
would be recognised by number, never given an amount, and have to be
settled by hand. A gateway seen in the last two minutes is refused
unless `--force` is given. A retired gateway that is still powered keeps
trying to connect; the server refuses it and says so once an hour in its
log, not as an alert.

## 3. A test, with the prediction written down first

| # | do this | predict this |
|---|---|---|
| 1 | Start `serve`, then the client | Laptop log: `LAB-001 connected`, `minted replace ... epoch 1, 50 number(s)`, then `acknowledged epoch 1`. Gateway: `pool POOL_REPLACE applied: ... 50 issued, N revoked` |
| 2 | `sqlite3 gateway.sqlite3 "SELECT status, COUNT(*) FROM validation_pool GROUP BY status"` | 50 `available`; the old ones `revoked`; `assigned` unchanged |
| 3 | Cash out a small amount at the cabinet | A ticket prints as before — the laptop is **not** involved. Unplug the network cable and repeat: it still prints (§3.1 rule 1) |
| 4 | `status` on the laptop, a second or two later | The ticket under TICKETS as `Open`, with the printed amount, `source egm` |
| 5 | Insert that ticket | Laptop log: `ticket-in LAB-001 ...NNNNNN: ALLOW 0x00 Open, <amount> cents`. Credits appear. Then `REDEEMED at LAB-001 (machine status 0x00)` |
| 6 | Print another, insert it, and insert the *first* again | Second: allowed. First: `REJECT 0x80 Redeemed` — note what the **cabinet shows**; §9.4 requires the wording be checked per brand |
| 7 | Insert an old ticket the stand-in has never heard of | `REJECT 0x80 not in tickets table`, and an alert `ticket_unrecognised` |
| 8 | `python -m gateway.service add-ticket 00-0000-0000-0000-0001 --amount 25.00`, with that ticket's real number and the amount you want it to be worth; insert it | Allowed for 25.00, whatever is printed on it. This is §12.7, a cashdesk-issued ticket |
| 9 | Stop `serve`. Insert a ticket | Refused after 2 s, returned. Insert again within 30 s: refused **immediately**. Cashout still works throughout |
| 10 | Restart `serve`; `python -m gateway.service replace-pool LAB-001` | A new epoch; the 50 unused numbers `revoked`; a ticket printed **and reported** before the replacement still redeems |

Step 6's second half and step 9 are the two worth watching closely. A
ticket paid twice, or a poller that waits thirty seconds instead of two,
would each be a defect in what is described here.

**What this run does not prove**, so nobody reports it as proven: more
than one gateway (the lease between two machines is tested in software
only); a restricted ticket on real hardware; behaviour at 1,500
connections; any brand but the one cabinet on the bench.

---

## 4. The wire, for whoever builds the real service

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
  once acknowledged (§2.4 below).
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
`_failed` or `_refused` — see §2.6.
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

## 5. Where this stands against the specification

Built and tested here: §7.2 batch acceptance, §7.3 signature
verification, §7.4 replacement, §9.1 the ticket-in sequence, §9.2 backoff
and cap, §10.1–§10.4 frame, authentication, replay protection, heartbeat
and drain, the `counters` table and `db_instance_id` (§6.2, B.2), §6.4
pruning of acknowledged rows (`examples/db_maintain.py`), and — beyond the
specification — pool sizing per gateway, rotation at 35 hours, the
row replay of §2.4, and machine identity per drained row (§2.3).

Not built: §8.1 TITO disable and re-enable; §8.2–§8.3 orphan matching and
the fast-path gate; §10.5 key rotation and revocation; §10.6 rate limits
and the alert ladder beyond a per-connection failure count; §10.7
on-demand reads over the link (the `host_requests` table still serves
them locally); number-level pool revocation (a rotation here retires the
whole pool); recovery of pool issuance after a restore (§2.4); everything
in §11.3–§12 beyond the ticket-in answer table and the lease.

Other commands of the stand-in, for the lab: `edit-ticket` and
`ticket-history` (re-value, re-open or inspect a ticket), and `push-aft`
(the `AFT_TRANSFER` above). `python -m gateway.service --help` lists them.
