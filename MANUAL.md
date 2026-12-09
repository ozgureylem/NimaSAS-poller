# NimaSAS User Manual

This is the manual for everything runnable in this repository: the
`saspy` library itself, and the example tools built on top of it —
`connectivity_check.py`, `commission_gateway.py` and `sql_poll_logger.py`
in depth, and the single-purpose diagnostic tools in §8. Each section
starts with a plain-language explanation of what the tool is for and how
to run it, then goes deeper into flags, internals, and troubleshooting.
Read as far as you need and stop — you don't have to read the technical
part of a section to use the tool.

§8 is different in kind: it records **what the machines actually
reported** between 26 and 30 October 2026, and the tools written to
settle each question. Where it disagrees with a planning document, the
measurement is the thing to trust.

The last part of this manual is a step-by-step guide to giving a poller
its own local SQL database, using `sql_poll_logger.py` as a worked
example.

If you just want to know "is this repo project's private planning
material in here" — see the licensing note in `README.md`. This manual
only covers the code.

---

## 1. What this repo is, in plain terms

A slot machine (an "EGM," electronic gaming machine) and a piece of
monitoring hardware ("the gateway") talk to each other over a serial
cable using a protocol called SAS — Slot Accounting System. The gateway
asks questions ("what are your meters right now?", "any new events?")
and the EGM answers. `saspy` is a Python library that speaks the
gateway's half of that conversation. The example scripts are small,
complete programs built on top of it:

- **`connectivity_check.py`** — "is this cable/port/address actually
  talking to a machine?" Run this first, on a new setup, before
  anything else.
- **`commission_gateway.py`** — does the same kind of check, but
  automatically, across many ports and addresses at once, and — once it
  finds a live machine — writes a small config file so you don't have
  to type connection details in by hand again.
- **`sql_poll_logger.py`** — polls a machine on a timer and saves what
  it reads into a local SQLite database file, so you have a running
  history instead of a single snapshot.
- **`poll_test_tool.py`** — ⚠ **lab gateways only.** A bench tool for
  sending long polls to a machine by hand — the ones this client
  implements, and codes of unknown provenance found elsewhere — and
  reading the raw response. See §9, and **do not run it before reading
  [POLL_TEST_TOOL_WARNING.md](POLL_TEST_TOOL_WARNING.md) and
  [POLL_TEST_TOOL_MANUAL.md](POLL_TEST_TOOL_MANUAL.md)**.

You do not need to use all of them. A lot of people will only ever run
`connectivity_check.py` once to confirm wiring, then write their own
program using the `saspy` library directly. The others are there
because they solve problems that come up often enough to be worth
sharing — except the last, which is a lab instrument and is deliberately
kept apart from the rest.

### 1.1 Before you start

You need:

- Python 3.10 or newer.
- The `pyserial` package installed (`pip install pyserial`) — only
  needed for talking to a real serial port; the protocol code itself
  has no dependencies.
- A serial connection to an EGM (or a lab/simulator that behaves like
  one), and the SAS address configured on that machine (usually `1`
  unless you've been told otherwise).

From the repo root:

```
pip install pyserial
python3 -m pytest        # optional — confirms the library works in your environment
python3 examples/connectivity_check.py /dev/ttyUSB0 --address 1
```

If that prints "Address is live," you're wired up correctly and can
move on to whichever tool fits what you're doing next. If it doesn't,
read connectivity_check.py's own troubleshooting section (1.3) below
before touching anything else — nearly every problem at this stage is
wiring, baud rate, or address, not code.

---

## 2. `connectivity_check.py`

### 2.1 What it's for

Point it at a serial port and an address, and it tells you, plainly,
whether anything is listening and responding correctly. It doesn't
change any state on the machine — every poll it sends is read-only.
This is the tool to run first on any new piece of hardware, any new
cable, or any time something that used to work stops working and you
need to rule wiring in or out before debugging further up the stack.

### 2.2 Basic use

```
python3 examples/connectivity_check.py /dev/ttyUSB0 --address 1
```

You'll see either a confirmation that the address is live (followed by
a few example reads: gaming machine ID, meters, enabled features), or
a clear statement that nothing responded, with the most common cause
named directly (wrong address).

The exit code is `0` if the machine responded, `1` if it didn't — so if
you're scripting a sweep across several ports, you can check
`$?` after each run instead of parsing output.

### 2.3 All flags

| Flag | Default | Meaning |
|---|---|---|
| `port` (positional) | — | Serial device, e.g. `/dev/ttyUSB0`, `/dev/ttyS0`, or `COM3` on Windows. |
| `--address` | `1` | SAS address to poll (valid range 1–127). |
| `--baud` | `19200` | SAS is fixed at 19200 baud by the spec; you should not normally need to change this. |
| `--cycles` | `3` | How many general-poll attempts before giving up and reporting no response. |
| `--timeout` | `1.0` | Seconds to wait for a response before considering that attempt failed. |

### 2.4 What's actually happening (technical)

The script opens the port via `saspy.serial_port.open_serial_port`,
wraps it in a `SASTransport`, and constructs a `SASClient` for the
given address. It then calls `client.general_poll()` in a loop up to
`--cycles` times. A general poll is the SAS mechanism for "does anyone
answer at this address, and do they have anything to report" — it's a
single address byte with the wakeup bit set (see §5.2 for what that
means), and the machine answers with a one-byte exception/event code.
Getting any valid response at all — even exception code `0x00`, meaning
"nothing new" — is what "live" means here.

Once an address answers, the script tries three long polls that are
guaranteed not to change machine state: Send Gaming Machine ID (`0x1F`),
Send Meters 10–15 (`0x0F`), and Send Enabled Features (`0xA0`). Any of
these individually failing (e.g. a machine that doesn't support a given
poll) is reported but doesn't stop the script — the point is to show
you what does and doesn't work, not to require everything to work.

### 2.5 Troubleshooting

- **No response at all, any address**: check the physical cable and
  that you're pointed at the right device file. On Linux, `dmesg |
  tail` after plugging in a USB-serial adapter usually shows which
  `/dev/ttyUSB*` it became.
- **No response at this address specifically**: this is the single most
  common failure. Confirm the address configured in the EGM's own
  operator menu matches `--address`.
- **Response arrives but garbled / exception raised inside the read**:
  usually a baud rate mismatch, though SAS is fixed at 19200 so this is
  rare unless you're on unusual hardware. Can also indicate wiring with
  swapped TX/RX.
- **Works sometimes, not others**: try raising `--timeout`; a busy bus
  or slow adapter can cause borderline timing. If it's still
  inconsistent, this is worth reporting (see README.md) with details of
  your adapter.

---

## 3. `commission_gateway.py`

### 3.1 What it's for

This is the tool you run once, when a gateway (the small computer
running this software) is physically attached to a new EGM for the
first time. Instead of you having to know or guess the port and
address, it scans for you, confirms it found a real machine by asking
it for its SAS version and serial number, and writes all of that into
a config file (`gateway.ini` by default) that every other tool and any
poller you write can load without you re-typing connection details.

Using this tool is optional. If you already know your port and address,
you can write the config file by hand in two minutes — see §3.4 for the
exact format — and skip this tool entirely.

### 3.2 Basic use

```
python3 examples/commission_gateway.py
```

With no arguments, it auto-discovers serial ports on the machine,
scans addresses 1–32 on each, and — if it finds exactly one live
address — asks you to confirm before writing `gateway.ini` in the
current directory.

### 3.2a Which port it chooses, when more than one answers

**Auto-discovery is every port the box has**, serial and USB:
`pyserial`'s own list, unioned with the `/dev/ttyS*`, `/dev/ttyUSB*`,
`/dev/ttyACM*` and `/dev/serial/by-id/*` nodes that actually exist.
Nothing is invented — a path is only tried if the node is there. The
union matters because on Linux `pyserial` keeps the `/sys/class/tty`
entries that name a driver, so an onboard UART can be missing from its
list on exactly the board whose UART is the one in use.

**Table C-7 decides between candidates.** Every address that answers a
general poll is then asked for one extended meter (LP `0x6F`), in the
same open session, and:

| what the scan found | what it does |
|---|---|
| exactly one port answers C-7 | **chooses it**, and says why |
| no port answers C-7, one answered the poll | **falls back to that one**, and says the cabinet is worth checking — a cabinet with no C-7 does not exist on these floors |
| **two or more answer C-7** | **stops outright, prompt or no prompt**, with exit code **2** and the candidate list. Operator, 2026-12-09: *"If two ports both answer c7, stop for a person."* Two cabinets, or one cabinet wired twice |
| two or more answer, none with C-7 | **stops**, for the same reason: there is no single port to fall back to |

A reply of size `0` for the probe meter still counts as C-7 present —
§7.21b lets a machine answer `0` for a meter it does not keep, and the
question here is only whether `0x6F` replies at all.

**The port chosen is the port written.** Never a default, and never the
first one scanned.

### 3.2b When the scan is ambiguous: what a person is actually asked

Operator, 2026-12-09: *"I would like it to be reflected to the server so
one of the candidate ports will be selected from the server."*

**Exit codes, because "a person must choose" and "nobody can choose" are
different outcomes:**

| code | meaning |
|---|---|
| `0` | a port was chosen and written |
| `1` | **nothing to choose from** — no serial ports, nothing answered, or a bad interactive choice. Somebody has to go to the cabinet |
| `2` | **candidates to choose from.** The list is printed and the `NIMASAS-CANDIDATES` line carries it |

Both are non-zero, so a caller that treats any non-zero as "stop" is
unaffected.

**One machine-readable line**, on stdout, which is the channel that
already crosses an SSH boundary — so a server running this remotely needs
no file transfer and no second command:

```
NIMASAS-CANDIDATES {"reason": "multiple_c7", "candidates": [{"port": "/dev/ttyS0", "address": 1, "c7": true, "serial_number": "000106719", "game_id": "...", "sas_version": "6.02"}, ...]}
```

`reason` is `multiple_c7` or `multiple_without_c7`. `--candidates-json
PATH` writes the same object to a file as well; a failure to write it is
reported and does **not** change the exit code, because the line above
already carried the data.

**Each candidate is named by its CABINET, not by its device node.** The
serial, game ID and SAS version are read for every candidate when the
scan is ambiguous — two extra long polls each, and only then. A person
asked to choose between `/dev/ttyS0` and `/dev/ttyS1` is being asked
which device node they prefer, which nobody on a floor can answer. Asked
to choose between serial `000106719` and serial `695276266`, they are
being asked **which cabinet this gateway is for**, and they can check it
against the label on the machine.

**To act on a choice**, re-run with `--ports` and a single
`--address-range`. The scan runs again and re-confirms C-7 on that port
rather than trusting the earlier list.

**And the caution the output carries:** two cabinets answering one
gateway may be a wiring mistake, and choosing one would commit it rather
than fix it. The list is there so a person can tell which case they are
in.

```
python3 examples/commission_gateway.py --output /etc/nimasas/gateway.ini --address-range 1-8 --yes
```

A more targeted, non-interactive run: only checks addresses 1–8, writes
straight to a specific path without asking for confirmation.

### 3.3 All flags

| Flag | Default | Meaning |
|---|---|---|
| `--output` | `gateway.ini` | Path to write the resulting config file to. |
| `--ports` | (auto-discover) | One or more specific ports to scan, e.g. `--ports /dev/ttyUSB0 /dev/ttyS0`. Skips auto-discovery when given — and narrowing to one port is how you resolve the two refusals in §3.2a without a prompt. |
| `--baud` | `19200` | See §2.3 — you should not normally need this. |
| `--address-range` | `1-32` | Range of SAS addresses to try per port. Accepts `N-M` or a single `N`. |
| `--poll-timeout` | `0.3` | Seconds to wait per address during the scan. Lower = faster scan, higher = more tolerant of a slow/busy line. |
| `--yes` / `-y` | off | Skip the interactive confirmation before writing. Refuses to guess if the scan found more than one live address even with this set — see §3.5. |

### 3.4 The config file it writes

```ini
[connection]
port = /dev/ttyUSB0
baudrate = 19200
address = 1
timeout = 1.0
reconnect = 1

[protocol]
sas_version = 602

[machine]
serial_number = TROP-0042
game_id = 01

[server]
ip = 10.20.0.5
port = 7101
```

`[connection]` is the only required section — `port` and `address` are
the only required keys within it; `baudrate` and `timeout` default to
19200 and 1.0 if omitted. `[protocol]` and `[machine]` are metadata the
commissioning tool fills in as a record of what it found; nothing in
`saspy` reads `[machine]` back programmatically — it's there for
humans and for audit trail.

`reconnect` **defaults to on**; set it to `0` only to restore the old
behaviour of exiting for a supervisor to restart. See §4.6 for the loop
itself and for what the server is told about the link. It is read from
`[connection]`, and a copy in the wrong section is a silent misconfiguration
of exactly the kind that costs a site visit — so if it is found in
`[machine]` or `[protocol]` instead, it is **honoured anyway** and the
loader prints a line telling you to move it. Values are `1/0`,
`true/false` or `yes/no`; anything else is an error, not a false.

`[server]` is where the gateway client finds the server, and it is
**optional** — a poller with no server link does not need it, and a gateway
that was given the address on the command line does not either. If you do
fill it in, **fill in both keys**: `ip` without `port` and `port` without
`ip` are both refused at load, in either direction, because half an address
is not a usable default and a gateway that silently fell back to one would
be worse than a gateway that would not start. `port` must be 1–65535.

You can write this file by hand with any text editor if you'd rather
not run the scanner — that's a fully supported path, not a fallback.

### 3.5 What's actually happening (technical)

For each candidate port, `scan_port()` opens it once and then tries a
`general_poll()` at every address in the range in sequence, on the
theory that (per §5.2) only one address should answer per physical bus
in a correctly wired 1:1 gateway/EGM setup. Every address that
responds is collected as a `(port, address)` candidate. If the scan
finds exactly one candidate, it proceeds automatically; if it finds
more than one, it either asks you to choose interactively, or, with
`--yes`, refuses outright rather than silently picking one — the
reasoning being that a wrong guess here writes bad wiring information
into a config file that everything downstream will trust.

Once a candidate is chosen, `describe_machine()` calls
`send_sas_version_and_serial()` (long poll `0x54`) and
`send_gaming_machine_id()` (long poll `0x1F`). Either can fail
independently (some machines/firmware don't implement `0x54`, for
instance) without aborting the run — a missing field is written as
empty/`(unknown)` rather than stopping the tool, since the primary
goal (finding the right port and address) doesn't depend on these
succeeding.

### 3.6 Troubleshooting

- **"No serial ports found"**: pass `--ports` explicitly — some
  environments (containers, some USB-serial chipsets) don't show up
  under auto-discovery.
- **"Nothing responded"**: same causes as connectivity_check.py §2.5 —
  wiring, address, or an address range that doesn't include the
  machine's actual configured address.
- **Multiple candidates found**: this normally means either the address
  range is too wide (catching noise or another device on a shared bus)
  or there's genuinely more than one machine wired to this gateway,
  which isn't the topology this tool assumes. Narrow `--address-range`
  or `--ports` to isolate the one you actually want.
- **SAS version / serial number shows "(unknown)"**: the address itself
  is confirmed live (the general poll worked) but long poll `0x54`
  didn't answer — could be unsupported by that machine's SAS
  implementation. This doesn't block commissioning; it just means less
  metadata in `[machine]`.

---

## 4. `sql_poll_logger.py`

### 4.1 What it's for

This tool runs one continuous poll loop against a machine and writes
everything it sees into a local SQLite database file: meters (a current
value plus a running history), ticket-out history, ticket-in capture,
and gateway-local cashout validation. One program, one poll loop, one
database — not four separate tools — because only one process can
safely own the serial port, and ticket/cashout capture depends on
seeing the same general-poll stream meters share the connection with
(see §4.4).

**Meters** cover as much of this client's meter coverage as fits in one
row: the six core counters (`0x0F`), the eight cumulative ticket meters
(`0x2F`, the only way to reach these), independent re-reads of several
of the same core counters via `0x19`/`0x1C` (`0x1C` also adds games
won/slot door opened/power reset), games since power-up/door-closure
(`0x18`), bill meters by denomination (`0x1E`), hand-paid cancelled
credits (`0x2D`), current hopper status (`0x4F`), unless
`--skip-last-accepted-bill-poll` is given a snapshot of the single
most-recently-accepted bill (`0x48`), unless `--skip-full-meter-sweep`
is given every other single-meter long poll this client implements
(`0x10`-`0x51`/`0x55`, roughly 39 more), unless `--skip-table-c7-sweep`
is given essentially the rest of Table C-7 — every remaining assigned
meter code (~154 more: per-denomination bill-acceptor counts,
SAS-validation-specific meters, AFT transfer meters, and more) read via
`0x6F` in ~13 chunked exchanges of 12 codes each, self-describing size
— and unless `--skip-validation-meters-sweep` is given the cumulative
count/amount for each of the 12 validation types (`0x50`, Table
15.13c), one exchange per type. See `ALL_METER_FIELDS` in
`sql_poll_logger.py` for the exact, current column list — north of 250
columns, that source list is the one this manual won't try to keep a
duplicate of. Several of these are deliberately redundant: three long
polls disagreeing about "total coin in" this cycle is a real finding a
single poll can never surface, and this is a reference/stress-testing
tool, not one trying to economize on wire traffic — see §4.4 and the
module docstring for the full reasoning, and the four `--skip-*` flags
above if any one sweep is too much traffic for your hardware — the
Table C-7 sweep is much cheaper per meter (12 per exchange) than the
single-meter one, so it's worth leaving on even where that one isn't
affordable, and the validation-meters sweep is the priciest per meter
actually obtained (no batching, and already redundant with Table C-7
codes `0x80`+). `--skip-last-accepted-bill-poll` is different in kind
from the other three: it isn't a cost lever, it's a compatibility one
— §7.11 warns some older machines don't support `0x48` at all, and
unlike `0x6F`'s per-meter soft-skip, that failure aborts the whole
exchange, so the flag exists for fleets where that would otherwise
fail every cycle. All of it lands in one row, one history table, in
one of two modes picked with `--mode`:

- **`ring`** (the default) — a single always-current-value row, plus a
  history table capped at a fixed size (oldest rows evicted) and
  written on its own, slower schedule. This is the shape to deploy on
  real gateway hardware, and the reasoning for why is worth reading —
  see §6.7.
- **`append`** — the original behavior: every poll writes a new,
  never-deleted history row. Right for a lab machine or a stress-test
  run on ordinary disk, where you want every sample and don't care
  about write volume.

**Ticket-out history** (`ticket_out_history`) is read two ways: once at
startup, every buffer position the machine holds (5–31 records,
non-destructive); and continuously, drained in full every time the
machine signals a new one is ready. Rows are deduplicated, so re-running
the startup read or seeing the same ticket both ways never double-counts
it.

**Ticket-in capture** (`ticket_in_events`) logs the validation data and
amount of every ticket a player inserts, the moment it happens.
`ticket_in_completions` separately logs how that cycle ended — stacked
or rejected, via exception `0x68` and a safe, read-only status query
(`redeem_ticket_status()`, long poll `0x71`/`FF`). Both stay
**read-only** — this tool never authorizes or redeems a ticket (see
§4.4 for why, and what happens to an unredeemed ticket); the second
table only observes an outcome that already happened, it never decides
one.

**Ticket-in history** (`ticket_in_history`) is those two tables joined
into the thing you actually want to look at — one row per ticket-in
cycle: when it went in, its validation number, what it was worth, when
the cycle ended, and an `outcome` (`redeemed`, `rejected`, `redemption
pending`, `awaiting completion`, …). Query it like any table:

```
sqlite3 gateway.sqlite3 "SELECT * FROM ticket_in_history ORDER BY inserted_at DESC LIMIT 5;"
```

Three things to know about it, because they're the difference between
reading it correctly and over-trusting it:

- **It's a view, not a table.** Nothing extra is polled or stored to
  produce it; it's derived from the two tables above every time you
  query it. That's deliberate — see §6.3.
- **`outcome` comes from the spec's own rule**, not a hand-maintained
  list: Table 15.12d states that the three most significant bits of
  `machine_status` give its category, so the view derives the outcome
  with `machine_status >> 5`.
- **Correlation is best-effort, and the view says so rather than
  hiding it.** A completion that comes back `FF` carries no validation
  data at all, so there's nothing to match it against — it appears
  with a `NULL` `inserted_at` instead of being silently glued to
  whatever ticket went in most recently. Likewise a ticket inserted
  but never seen to complete (still in escrow, or this tool started
  after the fact) shows as `awaiting completion` rather than
  disappearing. `NULL`s here mean "never observed," and that's
  information, not a defect.

**Gateway-local cashout validation** (`validation_pool`) is the other
direction: when a machine is ready to print a cashout ticket, it waits
for the host to hand it a validation number. This tool answers that
locally, from a pool you seed in advance (`--seed-validation-pool`, or
hand-inserted real numbers) — no server round-trip, which is exactly
the split the migration specification (V2) describes in §7.1 and §9:
cashout is answered by the gateway from a pool the server issued,
redemption is the server's decision. See §4.4 for the full mechanism
and §6.3 for why this direction gets a spend-from pool while ticket-in
only ever gets a read-only log. Every cycle also checks the pool's
*age* (`--pool-age-alert-hours`, default 36 — spec V2 §7.4 and §15): a
pool that stale is raised as an active, repeated alert, never used to
block dispensing — age isn't an integrity signal, it's a sign that
nothing is topping this gateway's pool up.

**General-poll reliability** (spec V2 §5.2): a failed general
poll is re-polled immediately, up to `--general-poll-retries` (default
3) consecutive attempts, rather than waiting out the rest of
`--interval` — SAS delivers one pending exception per poll, and an
undrained one is silently overwritten by the next with no trail at all.

Two asymmetries worth knowing before you rely on this. First: ticket-
*out* history has a real buffer on the machine, so the startup read
gets you history from before this tool ever ran; ticket-*in* has no
such buffer anywhere in SAS — the machine only ever exposes the
*current* redemption cycle, never a log of past ones, so
`ticket_in_events` can only ever contain tickets seen while this tool
was running. Second, in the other direction: cashout validation numbers
are something this tool *spends*, not observes — `validation_pool`
starts empty and stays empty until you seed it; nothing about starting
this tool conjures real, usable validation numbers out of nowhere (see
§4.4 for exactly what `--seed-validation-pool` numbers are and aren't).

### 4.2 Basic use

```
python3 examples/sql_poll_logger.py gateway.ini
```

This reads connection details from `gateway.ini` (the file
`commission_gateway.py` writes — see §3.4), polls the meters every 5
seconds, and writes to `gateway.sqlite3` in the current directory using
the default `ring` mode (history capped at 200 rows, written at most
once a minute). Press Ctrl-C to stop.

```
python3 examples/sql_poll_logger.py gateway.ini --mode append --db /var/log/nimasas/lab1.sqlite3 --interval 2 --cycles 500
```

A lab/stress-test run: logs every single poll (uncapped), polling every
2 seconds, and stops automatically after 500 cycles.

### 4.3 All flags

| Flag | Default | Meaning |
|---|---|---|
| `config` (positional) | — | Path to a gateway `.ini` file (see §3.4). |
| `--db` | `gateway.sqlite3` | SQLite file to write to. Created automatically if it doesn't exist. |
| `--interval` | `5.0` | Seconds to sleep between poll cycles (how often the machine is asked). Restricted to `0.2`-`5.0` — SAS 6.02 §2.3.3's own hard bounds for polling a single machine, rejected outright outside that range rather than just documented (see §4.4). |
| `--cycles` | `0` | Stop after this many cycles. `0` means run until Ctrl-C. |
| `--mode` | `ring` | `ring` (capped history, decoupled cadence — the deploy default) or `append` (uncapped, every poll — lab/stress use). |
| `--history-cap` | `200` | Max rows kept in the history table in `ring` mode. Ignored in `append` mode. |
| `--history-interval` | `60.0` | Minimum seconds between history writes in `ring` mode, outside a burst (see §4.4). Ignored in `append` mode — how often the *value* is checked (`--interval`) is not how often history is *recorded*. |
| `--burst-count` | `10` | Consecutive polls logged at full resolution, ignoring `--history-interval`, right after a meter decrease or a failed poll. |
| `--skip-ticket-out-backfill` | off | Skip the one-time startup read of the full ticket-out buffer (indices 1–31). |
| `--seed-validation-pool N` | `0` | Top up `validation_pool` to at least `N` `available` rows with random 16-digit test numbers. `0` means don't seed — do this if you're hand-inserting real numbers instead. |
| `--db-size-warning-mb MB` | `0` | Print a warning every cycle the database file is at or above this size — an early signal, not a substitute for the loud failure a full partition already produces on its own (see §4.4). `0` disables it. |
| `--skip-full-meter-sweep` | off | Skip the ~39 individual single-meter long polls each cycle (their columns are left `NULL`); every other meter poll (core, ticket, `0x18`/`0x19`/`0x1C`/`0x1E`/`0x2D`/`0x4F`, and the Table C-7 sweep below) still runs. Lighter per-cycle wire traffic for hardware where the full sweep isn't affordable — see §4.4. |
| `--skip-table-c7-sweep` | off | Skip the ~154-meter Table C-7 sweep (13 chunked `0x6F` exchanges; their columns are left `NULL`); every other meter poll still runs. Much cheaper per meter than `--skip-full-meter-sweep`'s target (12 meters/exchange vs. 1), so worth leaving on even where that one isn't affordable — see §4.4. |
| `--skip-validation-meters-sweep` | off | Skip the 12 `0x50` exchanges, one per validation type (their columns are left `NULL`); every other meter poll still runs. Explicitly redundant with the Table C-7 validation meters (`0x80`+) — deliberate cross-check, not waste — but `0x50` has no batching, so it's the priciest of the three sweeps per meter actually obtained — see §4.4. |
| `--skip-last-accepted-bill-poll` | off | Skip `0x48` (its columns are left `NULL`); every other meter poll still runs. Not a cost lever like the sweeps above — §7.11 warns some older gaming machines don't support `0x48` at all, and unlike `0x6F`'s per-meter soft-skip that failure aborts the *whole* exchange, so left on, it would fail every cycle on such a machine — see §4.4. |
| `--general-poll-retries N` | `3` | Consecutive immediate re-poll attempts on a failed general poll before waiting for the next `--interval` cycle (spec V2 §5.2). `1` disables retrying. |
| `--drain-priority` / `--no-drain-priority` | **ON** | Above 50% of the event budget §2.3.3 lets a host collect, defer the optional meter sweeps and spend the slots on general polls instead; resume below 30%. Coin in, coin out and games played are still read every cycle — only the 39 single meters, 13 Table C-7 chunks and 12 validation polls are deferred, and all of those are cumulative, so reading them a minute later costs nothing. A real time event the queue drops in the meantime is gone for good: no meter carries a player's turnover. **On by default since 2026-11-11**; it was off until the measurements settled the trade. `--no-drain-priority` turns it off and exists for measuring what the deferral is worth. |
| `--drain-fast-poll` | off | While drain priority is active, poll at the machine's advertised fast rate (§12.2) instead of `--min-poll-interval`, and go back the moment it ends. Table 7.14e bit 0 is where the machine says it supports this; a machine that has not said so is never polled fast. |
| `--drain-fast-poll-fallback SECONDS` | — | The rate to use during a drain when the machine advertises no fast rate of its own. |
| `--server-ticket-authority` | off | **Ticket-in answered by the server** (spec V2 §9). On exception `0x67` the poller writes the escrowed ticket's number to `validation_queries`; the gateway client (`python3 -m gateway.client`, a separate process) sends it as `VALIDATION_QUERY` and writes the answer back; the poller sends LP `0x71` with the server's code and the server's amount. The gateway decides nothing — not validity, not the amount, not even for a ticket it printed. With no client or no server, every ticket is refused with `0x80` and returned, which is correct and not a degraded mode: **a server outage must halt ticket-in** (MIGRATION-SPEC-AMENDMENTS A27). This is the only ticket authority there is — the `--lab-ticket-authority` file that once answered locally was removed the same day. The gateway client ships in this repository (`gateway/client.py`, documented in `LINK-PROTOCOL.md`); in a checkout without a reachable server, this flag refuses every ticket. |
| `--ticket-query-timeout SECONDS` | `2.0` | How long the poll loop waits for the server's answer to one ticket before refusing it locally. Nothing else is polled during the wait, so it is restricted to `0.1`–`4.0` — inside §2.3.3's 5 s ceiling. Spec V2 §15 lists `QUERY_TIMEOUT` as "pending lab"; this is a starting value. |
| `--ticket-query-backoff SECONDS` | `30.0` | After an unanswered query, refuse tickets locally **without asking** for this long (spec V2 §9.2), so customer reinsertion cannot amplify a slow server. |
| `--pool-age-alert-hours HOURS` | `36.0` | Print an active, repeated `ALERT:` line (and log a `PoolStale` row) every cycle the oldest available `validation_pool` number is at or above this age (spec V2 §7.4, §15). Never blocks dispensing. `0` or negative disables it. |

| `--rte` | off | **Real time event reporting (LP `0x0E`).** Exceptions then arrive as Table 12.5 event messages carrying DATA — a game's wager and win, a bill's denomination, a door's identity — instead of a bare code, and the decoded fields are stored as JSON in `machine_events.rte_fields`. §12.3 also lets the machine answer a LONG poll with an event instead of the reply; those are collected and stored with source `rte-interleaved` rather than discarded. RTE is turned off again on exit, including on Ctrl-C; §12 requires machines to power up in the ordinary mode, so a power cycle also clears it. |
| `--no-interrogate-on-connect` | off | Skip the startup interrogation. It is on by default because the first connect is the one moment with nothing to lose — no cycle has run, so the ~150 long polls cost no exception queue — and it is what later reconnects are compared against. |
| `--comms-gap-seconds SECONDS` | `30.0` | How long the link must be down before a recovery triggers a full interrogation. **NOT a data-loss threshold:** by §2.2.1's arithmetic the exception queue is gone after roughly 8 seconds of silence on a played machine and no sweep recovers it. This is the time it takes somebody to unplug a cable, walk to another cabinet and plug it in — which is what the interrogation detects. `0` disables it. |
| `--c7-probation-minutes MINUTES` | `10.0` | How long to spend deciding whether this cabinet answers Table C-7 **at all**; `0` disables the check and leaves the sweep on. A cabinet that does not implement LP `0x6F` does not refuse it — §4.4 lets it say nothing — so each chunk costs a full timeout, and §2.2.1's exception queue does not survive that every cycle. The decision comes early, after 3 consecutive sweeps answering zero codes, rather than waiting out the window. A sweep that answers SOME codes is healthy: the lab cabinet answers 125 of 162 and §7.21b makes the other 37 a legitimate absence. On a cabinet that already holds a stored verdict this check is **silent** when C-7 answers, and loud when it does not. |
| `--no-disable-gaming-until-c7-verdict` | — | Do **not** lock a cabinet out while the Table C-7 question is open. The gateway then uses the LP `0x2F` fallback and waits for a quiet cycle to coincide with a full sweep, which on a played cabinet can be days — measured on GW-002, 2026-11-30: half an hour on a cabinet whose C-7 had been proven eleven times, and no verdict. For measuring what the lockout is worth, not for a floor gateway. |
| `--disable-gaming-until-c7-verdict` | **ON** | **On a NEW EPOCH** — a new cabinet, a RAM clear, a machine change — lock the cabinet out of play (LP `0x01`) until the Table C-7 question is answered, then give play back (LP `0x02`). The gate is a DECIDED question, not a positive answer: C-7 verified, C-7 distrusted and no C-7 at all are all answers, so a cabinet that does not implement LP `0x6F` is not left disabled. Per §7.4.1 a disabled machine still allows **cash-out and change/attendant**, and an active one finishes its current game first, so no player's credits are trapped. Never fires on an ordinary comms-restored interrogation. **ON by default since 2026-11-30**, on the operator's instruction: *"c7 verdict is important, it must be on all the gateways and default on."* It was off, under the principle that remotely disabling a gaming machine is opted into and never inherited — a real principle, answered by measurement rather than discarded: a verified cabinet is dark for 0.8s not 47s, §7.4.1 leaves cash-out and change/attendant working, the bound is 120s, a lockout left by a dead process is cleared at the next start, the teardown gives play back on SIGTERM, and the gate refuses to fire at all on a cabinet that has not answered a long poll. Against that, a gateway without it reads money through a source nothing has cross-checked. |
| `--c7-verdict-timeout-seconds SECONDS` | `120.0` | The hard bound on that lockout. When it expires play is given back WITH the question still open, and the fact is recorded in `poll_errors`. A machine left disabled because a gateway died is worse than one running on the LP `0x2F` fallback: every meter is read either way. The clock bounds the time spent WAITING for a verdict, not the whole lockout. |
| `--serve-host-requests` | off | Serve inbound WfA pulls from the `host_requests` table. A server INSERTs a row naming a validation number and polls it for an answer; the poller services it at a poll-slot boundary — an on-demand pull takes the NEXT slot and never interrupts an in-flight poll. Most requests are answered from `ticket_out_history` at zero poll cost; only a ticket this gateway never saw print falls back to walking LP `0x4D`, and that walk is capped per visit, stops at the request's deadline, and records what it spent. **Off by default: it is the only inbound command channel this gateway has, and a gateway nobody is asking should not be listening.** |
| `--allow-server-aft` | off | **Let the SERVER move money onto this machine** (`AFT_TRANSFER`, §8.3). Off by default, and the default is the point: the standing posture for this gateway is read-only to the EGM, and reversing that should be something somebody typed for this cabinet rather than something a server can decide. Needs `--serve-host-requests`, which is the channel the push arrives on. The run's AFT caps still apply — same maximum pushes, same total, same minimum interval — because a bug on the far end of a socket is no less likely than one here. A refusal is recorded in the `host_requests` row and reaches the server, so a declined push never looks like one that was never asked for. |
| `--decline-aft-cashout` | off | Refuse §8.7 AFT host-cashout requests with an all-zeros LP `0x72`, so a cashout goes straight to the ticket path instead of burning ~8s in stage 1. **This moves no money.** |
| `--play-sessions` | **ON** | Record play sessions (`play_session_events`) and a money ledger (`money_events`), both **write-once** and both drained (a drained row is sent once and never again, so a fact that can change is another row rather than an update). **ON BY DEFAULT since 2026-12-03**, on the operator's instruction *"Let's enable play sessions by default"*. It was off until then for his own reason — the poller is in service and a session is bookkeeping, so a floor gateway changed nothing until he asked. Use `--no-play-sessions` to take one cabinet out of session recording. Measured cost: a session boundary row is 852 bytes and a money row 860, so a busy cabinet at 60 sessions and 150 money movements a day is 0.33 MB a day, about 10 MB across the 30-day retention window — against `--db-size-warning-mb 750` and meter history's own measured plateau near 275 MB. Both tables drain by themselves (the client finds every table with an `id` and a `synced_at`) and sort **after** the ticket and handpay priority list, so drain priority is untouched. A session boundary copies the meter values the cycle **already has** and **never polls** — a cycle carrying a full Table C-7 sweep measured 16.8 s while SAS §15.7 allows a system validation request ten, so an on-demand sweep at a boundary could cause a handpay. Each boundary row carries all 154 `c7_*` columns, `meters_source` naming the poll that filled them and `meters_polled_at` saying when they were read — that last one is how a genuine zero-wager session is told apart from two boundaries taken from one sweep. Boundary rows carry the four card columns (`card_number`, `card_present`, `card_in_at`, `card_out_at`) whether or not a reader is fitted — with none, `card_present` is 0 and the rest NULL, which is a complete record rather than a stub. Each row also carries **cumulative RTE totals** — games seen, wager and win — so holding `rte_total_games` against the Table C-7 games-played delta over the same segment turns "RTE was lost" into a count. They are levels like the meters beside them, so a segment's figure is the same subtraction for both. An **over-max bet** — a wager above the selected game's configured max bet, which no paytable can produce — is counted on the row and warned about loudly on the console, because a loyalty figure computed from such a wager is too high. The limit comes from LP `0x53` per game, falling back to LP `0x1F` for the machine; with neither read, no check is made rather than an alarm raised about the gateway's own ignorance. **S-16 opens a session on MONEY IN and nothing else** — never on standing credit, never on a game played, and never on a card; a card inserted anywhere between money in and money out is an ownership input the server resolves, and the gateway records the card **id** only, never a customer. A cashout does not close a session either: with restricted credit on the machine the first ticket is the cashable one and the customer plays on, so S-01 holds the session open while the C-7 restricted-credit meter is positive. `--credit-poll-every` is **not required**: the balance the closing rules read comes from C-7's own gauge in the snapshot each cycle already holds (MeterCode `0x0C`, the same meter LP `0x1A` returns), and the sampler only supplies a fresher reading of it. |

| `--no-play-sessions` | — | Turn session and money-ledger recording **off** for this cabinet. Here so one machine can be taken out without editing the unit file, and for measuring what the bookkeeping costs by running a window without it. A floor gateway should not use this. Money is unaffected either way at the SAS level — the cabinet's own meters and the ticket, handpay and AFT tables are untouched; what is lost is the session and segment attribution. |
| `--credit-poll-every N` | `0` (off) | Read the current-credits meter (LP `0x1A`) every N heartbeats, **on an empty queue only**. Feeds the credit-ledger detector in `rte_reconcile.py` — credits before minus wagers plus wins equals credits after — the only check that scores an individual game END. The cost is bounded by construction, not by N: the poll is issued only in the moment a heartbeat has just drained the queue to EMPTY, so no event was waiting for that slot. Under a button burst the queue is never empty and the poll never fires. |
| `--drain-fast-poll-interval SECONDS` | `0.040` | The rate `--drain-fast-poll` uses. Clamped at 40 ms — §12.2 names that number, and this project has polled below it once and recorded it as a bug. |
| `--drain-burst-preemptions N` | `12` | How many times ONE long poll may be pre-empted before the meter sweep gives up and lets drain priority engage. The rate probe cannot answer this: it has a 5-second floor, because one event in the first 50 ms reads as 20/s, and a burst arriving at the TOP of a sweep is inside that floor. This is a COUNT, not a rate, so it needs no floor. Set it ABOVE one spin's worth of events — a game start, its reel stops, a game end and the lamp toggles, a mean of 7.1 on the lab cabinet — or drain priority engages on ordinary play and starves the Table C-7 sweep. |
| `--pool-depth-alert N` | `10` | **Floor** under the low-water mark for `validation_pool`. The live mark is `max(N, 20% of the pool size at the last recorded fill)`, so it scales with the pool instead of alerting at 25-of-200 and 25-of-30 alike; N only binds for pools under 50. While available numbers are below it, print an active, repeated alert (and log one `PoolLow` row per episode) with the 24-hour consumption rate and a projection of how long is left. With no fill recorded, the mark falls back to N and the alert says so rather than quoting a percentage of a size nobody knows. A DIFFERENT QUESTION from `--pool-age-alert-hours`, which asks whether top-ups are reaching this gateway at all. |

### 4.4 What's actually happening (technical)

On startup, it loads the config with
`saspy.config.connect_from_config()` (opens the port, builds a
`SASTransport` and `SASClient` in one step) and creates the tables if
they don't already exist — see §6.3 for the meters schema. Unless
`--skip-ticket-out-backfill` is given, it then reads the machine's
entire ticket-out buffer once: indices 1 through 31 via
`send_enhanced_validation_information()` (long poll `0x4D`), which is
non-destructive at a specific index — it doesn't disturb the "unread"
state the live capture below depends on. Every non-empty record found
is stored in `ticket_out_history`.

Each cycle then does three things, in order:

**0. A validation_pool age check.** Independent of whether a cashout is
even pending this cycle — see step 1's `0x57` handling below for the
pool itself — every cycle checks how old the oldest still-`available`
row is. At or above `--pool-age-alert-hours` (default 36, per spec V2
§15's pool age flag) it prints an unmissable `ALERT:`
line and writes a `PoolStale` row to `poll_errors`, repeated every
cycle the condition holds — the same treatment as `--db-size-warning-mb`
above, not a quiet log entry. This **never blocks dispensing**: age
isn't an integrity signal (an old validation number is exactly as valid
as a new one), and D-16 is explicit that an age-based block would
recreate — on a slower clock — the correlated, outage-time TITO disable
the local pool exists to prevent in the first place. A pool this stale
almost always means either nothing is being dispensed, or nothing is
topping this gateway's pool up.

**1. A general poll.** This is the same `general_poll()` that
`connectivity_check.py` uses to check whether a machine is live, except
here its return value — the exception code — is actually acted on. On a
`SASError`, it's re-polled **immediately** — not deferred to the next
`--interval` cycle — for up to `--general-poll-retries` (default 3)
consecutive attempts, each failure logged as its own `poll_errors` row
(`general_poll(attempt N/M)`). This is the project's own Decisions
Annex D-09: SAS delivers exactly one pending exception per poll, and if
the host doesn't drain it fast enough the next exception silently
overwrites it — "the mirror of ghost redemption," a real event that
leaves no trail at all. Setting `--general-poll-retries 1` disables the
extra attempts and restores the plain one-shot behavior. "Immediate" is
paced, not zero-delay, and since 30 Oct 2026 the pacing is enforced in
the transport rather than by each caller — see §5.5. SAS 6.02 §2.3.3
forbids issuing **general polls or long polls** to a single machine
faster than once per 200 ms, both kinds out of one budget, so a retry
that fails fast (a checksum error, say) waits out whatever is left of
that window; a retry that already took 200 ms or more fires with no
extra wait. Once a poll
succeeds (first attempt or a later one), its exception code is
dispatched exactly as before:

- Exception `0x67` (ticket inserted) → read the ticket's validation
  data (long poll `0x70`) and insert it into `ticket_in_events`.
  Deliberately nothing more: this tool never calls `redeem_ticket()` to
  authorize or reject the ticket. Deciding whether to pay a ticket is a
  real business/security decision (see your project's own Decisions
  Annex on exactly this), and a reference poller has no way to make
  that decision correctly. Left unredeemed, the machine returns the
  ticket to the player on its own after a spec-guaranteed 30-second
  timeout — so running this against a real machine never risks an
  incorrect payout.
- Exception `0x68` (ticket transfer complete — the redemption cycle
  finished, stacked or rejected, not which one per the spec's own
  Appendix A note) → read the completion status via
  `redeem_ticket_status()` (long poll `0x71` with transfer code `FF`,
  a safe read-only status query — never a real `redeem_ticket()` call)
  and insert it into `ticket_in_completions`. `machine_status` `0xFF`
  ("no completed cycle since last polled") is logged as-is, not
  filtered — it means the exception fired but the cycle was already
  gone by the time this read landed, which is itself worth knowing,
  not an error. Nothing here correlates a completion back to the
  insertion that started its cycle — SAS gives no shared ID to join
  on, so the two tables are independent logs; see §6.3.
- Exception `0x3D` or `0x3E` (a ticket-out record is ready) → drain
  *every* currently-unread ticket-out record (long poll `0x4D`,
  function code `0x00`, which marks each one read as it goes) into
  `ticket_out_history`, stopping when the machine reports the buffer
  has nothing more unread. This drains in a loop, not just once, so a
  burst of several tickets printed between poll cycles is still
  captured in full rather than only the oldest of them.
- Exception `0x57` (system validation request — the machine is ready to
  print a cashout ticket and is waiting for a validation number) →
  read the pending amount (long poll `0x57`), take the lowest-numbered
  `available` row from `validation_pool`, and answer with it (long poll
  `0x58`). Three outcomes, each handled differently:
  - The machine acknowledges (status `0x00`) → the row moves to
    `assigned`, permanently — `validation_pool` doubles as its own
    audit trail of everything this gateway has ever handed out.
  - The machine rejects it (`0x80`/`0x81` — Table 15.8b) → the row is
    left `available`, since the number itself was never actually
    consumed.
  - `validation_pool` has no `available` row at all → nothing is sent;
    a `PoolExhausted` row is written to `poll_errors` and the machine's
    own 10-second cashout timer runs out on its own. This is the local
    equivalent of what your project's own design calls "pool_low" —
    this reference tool just logs it rather than raising an alert or
    disabling TITO.

  One race is handled explicitly: if `send_pending_cashout_info()`
  comes back with cashout type `0x80` ("not waiting for system
  validation," Table 15.7b), the exception fired but the cashout is
  already gone by the time this tool read it — nothing is answered,
  and no pool number is spent.
- Any other exception code, including `0x00` (nothing pending), is
  ignored by this tool.

If every retry attempt fails, the cycle moves on to meters anyway — a
general-poll failure, retried or exhausted, never blocks anything else.

**Every write goes through `_safe_commit()`**, not a bare `conn.commit()`
— if the commit fails (almost always `SQLITE_FULL`, the partition
holding the database file is out of space), it's reported loudly to
stderr rather than raised or silently dropped, and the loop continues.
This tool never deletes an existing row to make room, regardless of how
long that takes to matter — see §6.3's `synced_at` discussion for why,
and why that decision belongs to a future real sync process, not to
this tool guessing at a safe row count to keep. `--db-size-warning-mb`
gives you a signal *before* that happens: every cycle, if given, it
checks the database file's size and prints a warning once it's at or
above the threshold — a heads-up, not a fix, and not required for the
loud-failure behavior above, which happens regardless of whether you set
it.

**2. Meters.** `_poll_all_meters()` runs every meter poll this tool
knows (see §4.1's list and `sql_poll_logger.py`'s `ALL_METER_FIELDS`),
**all of which must succeed** before anything is written — the six core
meters (`0x0F`), the eight ticket meters (`0x2F`), `0x18`/`0x19`/`0x1C`/
`0x1E`/`0x2D`/`0x4F`, (unless `--skip-last-accepted-bill-poll`) `0x48`,
(unless `--skip-full-meter-sweep`) the ~39 single-meter polls, (unless
`--skip-table-c7-sweep`) ~13 chunked `0x6F` exchanges covering
essentially the rest of Table C-7, and (unless
`--skip-validation-meters-sweep`) 12 `0x50` exchanges, one per
validation type. This is a deliberate, explicit design choice, not an
accident of how the code happens to be structured: **any one poll in
this group failing aborts the entire cycle's meter write**, the same
as it always has for the original two. A row that's fresh in some
meter columns and stale (or missing) in others would misrepresent what
"as of `polled_at`" actually means, and that's just as true whether
it's 2 polls or 73.

**"Failing" means the exchange itself didn't succeed — a timeout, a
checksum error, anything the machine never coherently answered — not
"the machine doesn't have this specific meter."** Those are different,
and are handled differently. `0x6F` (the Table C-7 sweep) is
self-describing per meter: a code this EGM doesn't implement comes
back with size `0` (§7.21b), which `send_extended_meters()` treats as
a normal, present-but-absent result, and `_poll_all_meters()` follows
that — an unsupported meter writes `NULL` to just that one column and
the row is still written normally; it does **not** abort the cycle.
Given that almost no real machine implements literally all ~154 of
these codes, treating "doesn't have this meter" the same as "the
exchange failed" would make the sweep fail on essentially every real
EGM it's ever run against — an earlier version of this code did
exactly that (indexed the response dict directly, so an unsupported
meter raised an uncaught `KeyError` and crashed the whole tool, not
just that column); fixed, and covered by
`test_table_c7_sweep_meter_unsupported_by_the_machine_is_null_not_a_crash`.

On success of every poll, `meters_current` (always exactly one row) is
overwritten with the latest values from all of them, unconditionally,
every cycle. Whether that cycle *also* writes a new row to
`meters_history` depends on the mode:

In **both** modes since 2026-11-19, only if: this is the first poll ever, or
`--history-interval` seconds have passed since the last history write, or a
**burst** is active. **The mode decides whether old rows are ever evicted;
the interval decides how often one is written.** They used to be tangled:
append wrote every cycle and the interval was ring-only.

`--history-interval` unset means every cycle in `append` and 60 s in `ring`,
which is what each did before — so no existing command line changed. `0` is
every cycle explicitly.

**This is what lets a floor gateway run `append`.** The ring kept 200 rows —
a few hours, which is not a disaster-recovery window. Append with a cadence
keeps the full 720-hour retention instead, and the cadence sets the price:

| `--history-interval` | rows/day | over the 720 h window |
|---|---|---|
| unset in append (every cycle) | ~9,072 | ≈ 255 MB |
| **89 s — what the floor ships** | **~971** | **≈ 27 MB** |
| 1800 s | ~48 | ≈ 1.3 MB |

`deploy/nimasas-poller.service` ships **89 s**: thirty days of meter history
at roughly a minute and a half of resolution, for about 27 MB against a
512 MB warning.

**89 is prime on purpose.** `--full-meter-interval` is 593 and
`--validation-meters-interval` is 293, both prime for the same reason: a
round cadence beats against the others and bunches writes into the same
cycles instead of spreading them.

A burst starts when any *cumulative* meter value goes down since the
last successful poll (SAS meters are cumulative counters — a decrease
usually means something worth a closer look, like a meter rollover or a
reset), or when any poll in the group fails outright, or when a caller
embedding `poll_and_log()` directly (rather than running this as a
script) passes `anomaly=True` from its own logic. A handful of fields
are gauges, not counters — current hopper level/status, current
credits, selected game number — and are excluded from this check (see
`GAUGE_METER_FIELDS`), since a decrease there is normal operation, not
an anomaly. Once a burst starts, it writes the next `--burst-count`
successful polls to history at full resolution — one per cycle, cadence
ignored — before returning to the normal interval. This is deliberate:
that's where the diagnostic value actually is, and it's cheap precisely
because it's rare.

**The ring is a soft cap, and since 2026-11-18 it is soft in one more way.**
It evicts **only rows the server has acknowledged** — never one the server
has not seen, because *disk is recoverable and a deleted unacknowledged row
is not.* Two consequences follow, and the second is new:

- **Through a server outage the ring stops capping** and the table grows at
  the append rate until the link returns.
- **On a gateway whose rows are never acknowledged the ring never caps at
  all.** That includes a poller run on its own, without
  `python3 -m gateway.client` draining beside it — the ordinary lab and
  commissioning state. There, `--mode ring` behaves like `--mode append`.

There used to be a fallback for exactly that case: with no acknowledged row
anywhere, it evicted by count instead. It was removed because **an outage
degenerated into that case, and the fallback then deleted the very rows the
rule exists to protect.** The eviction deletes acknowledged rows outside the
newest `cap`; during an outage the newest `cap` rows are all unacknowledged,
so every acknowledged row goes, none are left, and the fallback took over.
The protection lasted `cap` cycles — about three hours at the defaults.

The poller states this at startup in ring mode. `--db-size-warning-mb` is
the backstop, and `db_maintain.py status` reports the row count.

On a `SASError` from *any* poll in the group, the exception's type,
message, and the specific poll that failed are inserted into
`poll_errors` (see §6.3; its shape changed on 2026-11-18, when it gained
a `synced_at` so that it drains and can be pruned at 720 h — nothing
about when or what it records changed), and **nothing** is written to `meters_current` or
`meters_history` that cycle. The loop continues after `--interval`
seconds either way; one bad exchange — a timeout, a checksum failure,
anything — never stops the run. `--skip-full-meter-sweep`,
`--skip-table-c7-sweep`, and `--skip-validation-meters-sweep` are the
practical cost levers if this many polls per cycle (8 grouped polls,
`0x48`, ~39 single-meter ones, ~13 Table C-7 chunks, and 12 validation
types — 73 total by default) is more wire traffic than your hardware
or `--interval` can absorb. They're independent and asymmetric: the
Table C-7 sweep covers roughly four times as many meters (~154 vs.
~39) in about a third as many exchanges (13 vs. 39), since `0x6F`
batches 12 meters per request — so if only one has to go, drop the
single-meter sweep first; the validation-meters sweep is the priciest
of the three per meter actually obtained (no batching at all, one
exchange per meter, and already redundant with Table C-7 codes
`0x80`+), so it's usually the first thing to drop if you need the
wire traffic back without losing Table C-7's own coverage of the same
counters. `--skip-last-accepted-bill-poll` is a different kind of
lever — not cost, compatibility: see §4.5 for why leaving it on can be
actively harmful on machines that don't support `0x48`.

**Is 73 exchanges a cycle actually fast enough on real hardware?**
This manual won't guess — every cycle's own log line answers it
directly: `meter_poll=X.XXXs/Nlp+Mgp` is measured wall-clock time
against whatever `sql_poll_logger.py` is actually talking to, not a
theoretical wire-speed calculation. `N` is the long polls the cycle
sent and `M` the heartbeat general polls it sent between them; §2.3.3
counts both against one budget, which is why both are printed. Both are
counts of what *happened*, so a Table C-7 sweep that `--table-c7-interval`
left for a later cycle does not inflate them. Run it against your lab's real
EGM(s) and read that number back; if it's a meaningful fraction of
`--interval`, you'll also get an unmissable `WARNING: meter poll took
X.XXXs ... at or above --interval Ns` line the moment the sweep alone
doesn't leave room for the general poll and the configured sleep. At
that point `--skip-full-meter-sweep`, `--skip-table-c7-sweep`,
`--skip-validation-meters-sweep`, or a larger `--interval` are the
practical levers — which combination depends on whether you need those
columns refreshed every cycle or can live with them stale/`NULL`.

### 4.5 Troubleshooting

- **Starts, then immediately exits with a `SASError`**: this is
  `connect_from_config()` failing to open the port — check the config
  file's `port` value and that nothing else has the port open.
- **"Could not exclusively lock port"**: something else already has that
  port open — almost always another copy of one of these tools. **Only
  one process may use a port at a time.** SASTransport's single-flight
  lock is a threading lock, so it only serializes callers inside one
  process; two processes on one port interleave their bytes mid-frame,
  and the symptom is *not* an obvious "port busy" but garbled responses,
  checksum failures and protocol bugs that don't exist. The port is
  therefore opened with `exclusive=True` so the second process fails
  immediately and unmistakably instead. If you want to run
  `connectivity_check.py` against a machine this poller is watching,
  stop the poller first.
- **Runs but every cycle logs to `poll_errors`**: the config's address
  or port is wrong, or the machine stopped responding after
  commissioning (loose cable, power-cycled EGM). Run
  `connectivity_check.py` against the same port/address to isolate
  whether this is a `sql_poll_logger.py` problem or a wiring problem —
  it usually isn't the former (stop this poller first; see the
  exclusive-lock note above).
- **`meters_history` looks sparse compared to how often it's polling**:
  expected, in `ring` mode — history is written on its own
  `--history-interval` cadence, not every poll. `meters_current` is
  still fresh every cycle; check that first if you want the latest
  value, not `meters_history`.
- **`meters_current`/`meters_history` stop updating, but `poll_errors`
  is filling up**: `poll_name` names exactly which of this tool's many
  meter polls is failing (`send_meters_10_through_15`,
  `send_selected_meters(ticket_meters)`, `send_meter(SEND_TRUE_COIN_IN)`,
  etc.) — check the error's own type/message column first. Any one of
  them failing blocks that cycle's *entire* meter write (see §4.4), so
  this isn't a partial-data situation to work around, it's a real
  problem with that specific long poll on this machine.
- **Every cycle logs a `send_meter(...)` failure and nothing else looks
  wrong**: this machine doesn't answer one (or several) of the ~39
  single-meter polls in the sweep — some SAS implementations only
  support a subset of Appendix B. `--skip-full-meter-sweep` drops that
  whole sweep (leaving its columns `NULL`) while keeping every other
  meter poll working normally; that's the practical fix if this
  machine simply doesn't speak all of them.
- **Every cycle logs a `send_extended_meters(chunk N/13)` failure**:
  this machine doesn't answer `0x6F` at all, or rejects a specific code
  inside that chunk — check whether `send_extended_meters_group` (LP
  `0x1C`, a different long poll, also `0x6F`-shaped in Table 7.21 but
  not the same request) succeeds; if it does but the Table C-7 sweep
  doesn't, this machine likely has a narrower LP `0x6F` implementation
  than the spec's own maximum. `--skip-table-c7-sweep` is the practical
  fix — every other meter poll, including the single-meter sweep,
  keeps working.
- **Every cycle logs a `send_last_accepted_bill_information` failure
  and nothing else looks wrong**: §7.11 explicitly warns that older
  gaming machines not sending exception `0x4F` may not support `0x48`
  at all — unlike the Table C-7 sweep's per-meter soft-skip, this is a
  whole-exchange failure, so it blocks every single cycle's row write
  on such a machine until you act. `--skip-last-accepted-bill-poll` is
  the fix — not a cost/traffic lever like the others, a compatibility
  one for exactly this situation.
- **Every cycle logs a `send_validation_meters(TYPE)` failure**: this
  machine doesn't answer `0x50` at all, or not for that specific
  validation type. `--skip-validation-meters-sweep` is the practical
  fix; the same counters (for the 12 types that map to real activity)
  are also available via the Table C-7 sweep's `0x80`+ codes, so
  dropping `0x50` here doesn't necessarily mean losing the data if
  `--skip-table-c7-sweep` isn't also set.
- **`poll_errors` shows repeated `general_poll(attempt N/M)` rows**:
  expected on a flaky link — each consecutive immediate retry (up to
  `--general-poll-retries`) is logged individually, numbered, so you
  can see the retry sequence rather than one opaque failure. If `M`
  attempts fail every cycle, that's a real, persistent link problem
  (loose cable, wrong address, a machine that's actually down), not a
  transient one — `connectivity_check.py` is the next step, same as
  above.
- **A console line starts with `ALERT: validation_pool's oldest
  available number is ...`**: the pool hasn't been topped up in
  `--pool-age-alert-hours` (default 36h) — in this reference tool, that
  almost always means `--seed-validation-pool` was only run once and
  the pool has simply been consumed by test cashouts since. Re-seed it,
  or lower `--pool-age-alert-hours` if 36h doesn't suit a fast lab
  test cycle. This never blocks dispensing on its own (spec V2
  §7.4) — it's a health signal, not a validity check.
- **Database file grows large during a long `append`-mode stress run**:
  expected — that mode never deletes rows by design. Either plan disk
  space accordingly or switch to `ring` mode, which won't grow past
  `--history-cap` rows in its history table (`meters_current` is always
  one row in either mode). See §6.7 for why this distinction exists.
- **`ticket_out_history` is empty even though the machine has printed
  tickets before**: check whether `--skip-ticket-out-backfill` was
  passed — without it, the startup read should find whatever the
  machine's buffer currently holds. If the flag wasn't passed and it's
  still empty, the buffer itself may genuinely be empty (it holds at
  most 31 records and is overwritten oldest-first — old tickets fall
  out of it over time, this tool or no).
- **`ticket_in_events` is missing a ticket you know was inserted**:
  this table can only ever record tickets seen while the tool was
  running — see §4.1's note on the ticket-in/ticket-out asymmetry.
  There's no way to retroactively pull ticket-in history from the
  machine; if the tool wasn't running when a ticket came in, that
  event is gone.
- **A ticket sits in escrow and is never picked up in `ticket_in_events`**:
  confirm the general poll is actually returning `0x67` for it — a
  machine not configured for the validation mode this tool expects
  (or one being polled by a different, competing host) may not report
  the exception this tool is watching for.
- **Every ticket in `ticket_in_history` says `awaiting completion`, and
  `ticket_in_completions` stays empty**: expected, and probably not a
  bug — read this before reporting one. This tool never authorizes a
  redemption, so it never sends the redeeming long poll `0x71`. Per
  §15.12, a gaming machine that doesn't receive a `0x71` within 30
  seconds of the ticket going in simply returns it to the player. The
  spec describes exception `0x68` as what the machine issues once a
  transfer *the host accepted* has been stacked or rejected — so on a
  read-only host like this one, there may be no `0x68` to capture at
  all, leaving the insert half recorded and the completion half
  genuinely absent. `awaiting completion` is the view reporting that
  accurately rather than inventing an ending. Whether a real EGM fires
  `0x68` on the 30-second timeout-return path is an open question the
  spec doesn't settle plainly — if you *do* see completions appear on
  that path, that's a genuine finding worth reporting upstream, not a
  malfunction. Seeing `redeemed`/`rejected` outcomes requires a host
  that actually authorizes redemption, which this tool deliberately
  is not (§4.4).
- **A cashout never gets a validation number and the machine falls back
  to another payout method**: check `validation_pool` for any
  `available` rows first — `--seed-validation-pool` has to actually be
  passed (or real numbers hand-inserted) before this tool has anything
  to hand out, and it defaults to not seeding at all. A `PoolExhausted`
  row in `poll_errors` confirms this is what happened, versus a wiring
  or configuration problem further up.
- **`send_validation_number` keeps getting rejected (status `0x80` or
  `0x81`)**: the machine either isn't currently waiting for system
  validation (the race this tool already checks for via cashout type
  `0x80` on the read side, §4.4) or isn't configured for system
  validation at all — confirm the machine's validation mode before
  assuming the pool numbers themselves are the problem. Rejected
  numbers are left `available` for reuse, so this doesn't burn through
  the pool on its own.
- **A `FAULT: database write failed` line appears on stderr**: the
  partition holding the database file is almost certainly full — that
  row was not saved, and none of this tool's other rows were deleted to
  make room (§4.4/§6.6 explain why it never does that). Free space on
  that partition, or move the database file to one with more; running
  with `--db-size-warning-mb` set going forward gives you a warning
  before this happens instead of only after.

---

### 4.6 Running it on a gateway (exit codes and restarts)

This script is a foreground program, not a daemon. On a real gateway,
run it under a process supervisor and let the supervisor own restarts.

| Exit code | Meaning | What a supervisor should do |
|---|---|---|
| 0 | Finished the requested cycles, or Ctrl-C | Nothing |
| 2 | The serial port could not be opened at startup | Restart with backoff; alert if it keeps failing — this is usually a wrong port name, a missing adapter, or a permissions problem, none of which fix themselves |
| 3 | The serial port failed **mid-run** | Restart |

Exit 3 is the one worth understanding, because it is the normal
consequence of a USB-serial adapter re-enumerating — unplugged, cable
flexed, or the host power-saving the port. pyserial raises out of the
read, which is not a `SASError`, so the poller treats it as fatal rather
than as a failed poll and stops.

**The reconnect loop, and why it is on by default.** When the serial port
fails mid-run — the adapter unplugged, power-saved, or a flaky cable — the
poller reopens it itself. `[connection] reconnect = 0` turns that off and
restores the old behaviour of exiting for a supervisor to restart.

This project refused a reconnect loop for months, and the reasoning is
worth keeping because it shaped how the loop works:

- *Reopening the port papers over a physical fault somebody should be told
  about.* Still true, and answered by making the loop **loud** rather than
  by refusing to have one: every attempt prints, and every outage writes a
  `poll_errors` row, so a cable that keeps falling out is a number somebody
  can count instead of silence.
- *A re-enumeration can change the device name, so reopening `ttyUSB0`
  blindly might attach to a different machine's adapter.* Answered
  directly: the loop **re-reads the config file** on every attempt, so the
  port resolves by name exactly as a supervisor restart would. It is
  equivalent to the restart it replaces, not a shortcut around it.
- *A swapped cabinet would be logged under the wrong identity.* Answered
  since 2026-11-15, before the loop existed: a reconnect forces an identity
  read, and a cabinet that is not the one we were talking to opens a
  `machine_changed` epoch (§5.12). The server is never told the same EGM
  continued.

Attempts are bounded (ten, with backoff to thirty seconds). After that the
poller exits and lets the supervisor restart it, because a loop that never
ends is a gateway that never tells anyone.

The default is on because of what these gateways are. They use hard
serial ports, not USB adapters, so there is no re-enumeration to rename a
device. No asset number is used more than once on a floor, so a swapped
cabinet is identifiable. And they are headless with no SSH, so a poller
that exits for a supervisor that cannot be reached is a site visit.

**What the server is told about the link.** The poller keeps a one-row
`sas_link_status` gauge, written **only when the state changes** so that
`since` survives and an outage can be aged from it. The gateway client
reports it to the server as `sas_link`, on **two** messages: every
heartbeat, and every `EVENT_BATCH` answering a `PULL_INVITE`. The shape is
in `LINK-PROTOCOL.md`; `state` is `up`, `reconnecting` or `down`, where
`down` means the loop used all ten attempts and gave up.

Read it **with `said_s_ago`, never alone.** The field exists because
`egm_status.online` cannot answer this question — that is derived from how
stale `meters_current` is, and a stale meter table has two causes needing
opposite responses:

| `state` | `said_s_ago` | what it means |
|---|---|---|
| `up` | small | healthy |
| `reconnecting` / `down` | small | **the cable** — send someone to the cabinet |
| `up` | large | **the gateway** — the poller is gone; that state is its last word, not current news |

A gateway that has never written the gauge sends `null`, not a default of
`up`: a guess about the one thing being asked is worse than an admission.

It is on the batch as well as the heartbeat because a `PULL_INVITE` is the
moment the server is about to **act** on those rows, and it should not have
to correlate them against a heartbeat from some other second. That matters
most when `events` is empty — a cable that is out means there is nothing to
drain, and an empty batch is otherwise indistinguishable from a quiet
floor. It is **not** on the batch instead of the heartbeat: a pull only
tells the server what it thought to ask, and a gateway that has stopped
answering is the case no pull reaches. Treat the heartbeat as the liveness
signal and the batch field as provenance for that batch.

**Giving up raises an alert, once.** When the loop exhausts its attempts
and sets `state: "down"`, the gateway sends an `ALERT` of kind
`sas_link_down` — because a field somebody has to read is not the same as
being told, and a gateway that gives up quietly at 03:00 is the failure
this whole section exists to prevent.

Once, and the mechanics matter:

- **`reconnecting` never alerts.** Ten attempts take about 3.3 minutes, and
  a badly seated cable could flap all night; alerting on each transition
  would train somebody to ignore the channel.
- **"Once" is keyed on the gauge's `since`, not on a flag in memory**, so
  the same give-up cannot alert twice even if the gateway client process
  restarts and re-reads the row — while a link that recovers and gives up
  *again* has a new `since` and is a new alert, which it should be.
- **An alert the socket refuses is not counted as delivered.** It is
  retried on the next heartbeat. Marking it done on a failed send would
  restore exactly the silence it exists to prevent.

**What still cannot be alerted on, and a server has to derive itself:**
`state: up` with a large `said_s_ago` — the poller died without writing
anything, so the process that would have raised the alert is the one that
is gone. Nothing inside this gateway can report its own absence; only the
server noticing a stale heartbeat can. Treat that pairing, and not just
this alert, as the condition to act on.

Anything already committed to SQLite is safe across all of this; the
database is closed cleanly on every exit path above.

For a stable device name that survives re-enumeration, bind the adapter
by its serial number with a udev rule and point the config at that:

```
# /etc/udev/rules.d/99-nimasas.rules
SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", ATTRS{serial}=="AB0KXYZW", SYMLINK+="ttySAS0"
```

A minimal unit:

```ini
# /etc/systemd/system/nimasas-poller.service
[Service]
ExecStart=/opt/nimasas/.venv/bin/python /opt/nimasas/examples/sql_poll_logger.py /etc/nimasas/gateway.ini
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
```

`Restart=always` rather than `on-failure` so a clean stop is also
restarted; use `on-failure` if you want Ctrl-C/exit-0 to stay stopped.

#### Keeping the database from growing: `db_maintain.py` and its timer

Do **not** schedule a plain `VACUUM`. It rewrites the whole file and holds
it while it does; a cashout that arrives in that window runs out its ten
seconds (SAS 6.02 §15.7) and becomes a handpay. It also needs free disk
about equal to the database. `examples/db_maintain.py` does the part a
running gateway can afford:

```
python3 examples/db_maintain.py status --db gateway.sqlite3
python3 examples/db_maintain.py run    --db gateway.sqlite3
```

`run` returns free pages to the filesystem a few hundred at a time — each
step a transaction of milliseconds, with the poller writing in between —
and checkpoints the write-ahead log. It is safe beside a running poller and
is what the timer runs.

Two things to know before expecting the file to shrink:

- **A database created before 2026-11-15 needs a one-time conversion.**
  Incremental vacuum only works in `auto_vacuum = INCREMENTAL` mode. Since
  that date `open_gateway_db` sets it at creation (spec §6.1 asks for it
  "from the first creation of the database"), so **a fresh floor gateway is
  already INCREMENTAL and needs nothing**. Check which you have with
  `db_maintain.py status`, which prints the mode. Converting an older file
  takes one full `VACUUM`, so do it once, with the poller **and** the
  gateway client stopped:

  ```
  sudo systemctl stop nimasas-poller
  python3 examples/db_maintain.py enable-auto-vacuum --db gateway.sqlite3
  sudo systemctl start nimasas-poller
  ```

  The command checks the process table and refuses if anything is still
  writing, refuses without room for a second copy of the file, and runs
  `integrity_check` before and after. Until it has been run, `run` says so
  on every invocation and changes nothing.

- **A vacuum only returns what has been deleted.** The drained tables
  shrink only with `--prune-acked`, which deletes rows the **server has
  acknowledged**, once they are older than their table's retention:
  72 hours for `machine_events`, 30 days for every other drained table
  (tickets, AFT completions, handpays). A row the server has not
  acknowledged is **never deleted**, whatever its age. It is off on the
  command line and on in the timer's unit.

  `meters_history` **is** pruned, since 2026-11-18: it drains, and its
  window is 72 hours after acknowledgement, like `machine_events`. That is
  what bounds `--mode append` — roughly 25 MB of meter history at the
  lab's measured rate. A gateway with no server acknowledges nothing and
  so prunes nothing; there `--mode ring` caps the table itself and
  `--db-size-warning-mb` is the backstop.

To schedule it (every 12 hours, at **03:45 and 15:45 local time** by
default — edit `OnCalendar` to taste):

```
sudo cp deploy/nimasas-db-maintain.service deploy/nimasas-db-maintain.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now nimasas-db-maintain.timer
journalctl -u nimasas-db-maintain.service -n 20
```

**Local, not UTC, and that is a deliberate trade.** The `OnCalendar` lines
carry no `UTC` suffix, so systemd reads them in the gateway's own zone. The
properties are in different zones — Belize is UTC−6, Trinidad UTC−4 — so no
single UTC time is the quiet hour at both: 09:20 UTC, the old default, is
03:20 in Belize but 05:20 in Trinidad. Written locally, one unit file gives
every property its own small hours with no per-site edit.

**What it costs: the gateway's zone has to be right, and nothing will tell
you if it is not.** A headless unit imaged from one property's master and
shipped to another keeps the master's zone and then vacuums at the wrong
local hour — silently, because this job is built to survive running beside
a busy poller, so nothing fails and no alert fires. **Check it at
commissioning:**

```
timedatectl                                  # confirm the zone and the clock
sudo timedatectl set-timezone America/Belize  # or America/Port_of_Spain
systemctl list-timers nimasas-db-maintain.timer   # shows the NEXT real fire time
```

That last command is the one worth running: it prints the next fire time as
the gateway itself computes it, which settles the zone question without
arithmetic.

Two details before anyone treats 03:45 as exact. `RandomizedDelaySec=600`
spreads the run over the following ten minutes, so it fires between 03:45
and 03:55 — deliberate, so a floor of gateways does not hit the hour
together. And neither property observes DST, so the local-time trap that
bites `Persistent=true` elsewhere — a run skipped or doubled at the
changeover — does not arise here. A property that did observe it would want
these times moved off the changeover hour.

The timer maintains **one** database: the one in the unit's `ExecStart`,
which is the one `nimasas-poller.service` writes. A poller started by hand
against a different file is not covered and that file grows unbounded;
run `db_maintain.py` against it yourself, or point the unit at it.

The unit as shipped runs with `--prune-acked`. Once the server has a
row, the server's copy is the record; analysis tools that read the
gateway's own database stop seeing events older than three days. Remove
the flag from `ExecStart` to delete nothing.

**It also runs with `--require-zero-credits`, and that is the one flag not
to remove.** The scheduled run does nothing at all while there is money on
the machine. A customer who asks to cash out while the write path is held
cannot be answered inside the ten seconds §15.7 allows, and **the machine
locks into a handpay** — the defect this gateway exists to remove. A refused
ticket in the same window costs nothing by comparison, because the gateway's
state is untouched. Credits are the precondition for a cashout, so zero
credits removes the risk.

The gate lives in `db_maintain.py run`, not in the timer, so a server
driving the tool on its own schedule gets it from the same place and neither
scheduler can forget it. It is **off on the command line and on in the
unit**, the same arrangement as `--prune-acked`, so running it by hand on an
out-of-service cabinet is not blocked by whatever figure the database holds.

A deferred run **logs why and exits 0**, because a deferral is the flag
working; the next firing tries again. Two readings count as "do not", never
as zero:

| reading | what happens |
|---|---|
| credits are non-zero | deferred, with the figure and its age in the journal |
| the newest figure is older than `--credit-max-age-s` (120 s) | deferred — the poller is not writing, so the machine's state cannot be established |
| no `credit_samples` row and no `meters_current` row | deferred — this database cannot say, which is not the same as zero |

**Deferring costs disk; proceeding on a guess costs a handpay.** The figure
it reads is the same one, from the same two sources in the same order, that
the heartbeat reports as `credit_meter` — so a deferral can always be
explained against what the server saw.

#### If a server schedules this instead of the timer

A server can drive `db_maintain.py run` on its own schedule rather than
leaving it to `systemd`. Three rules, and the first overrides everything
else in this section.

**Vacuum only when `credit_meter` is zero — and `run` already enforces it.**
Pass `--require-zero-credits` (the timer's unit does) and the tool defers
itself; a server does not have to implement the gate, only decide whether to
pass the flag. The heartbeat's `credit_meter` is the same figure the gate
reads, so a server can also check it before calling. The reason is not
tidiness:

| what a customer does mid-vacuum | cost |
|---|---|
| inserts a ticket or a bill | **none worth avoiding.** It is refused and returned. The gateway's state is untouched, because the poller is not running. |
| **asks to cash out** | the host cannot answer inside the ten seconds §15.7 allows, so **the machine locks into a handpay** |

**The second row is the whole reason this gateway exists.** A handpay
created by our own maintenance window is the defect the project was started
to remove, and it is strictly worse than any refused ticket. **Credits on
the machine are the precondition for a cashout**, so a vacuum that waits for
`credit_meter == 0` cannot cause one.

**Do not override the gate on a timer.** If a cabinet has not been at zero
credits for days, that is a condition to report, not to vacuum through. The
run is cheap to postpone: it reclaims only what retention has released, so
there is little to do and skipping one is not a backlog. Postponing costs
disk; overriding costs a handpay.

**Two things the gate does not cover**, worth keeping the window short for
rather than worth abandoning it:

- `credit_meter` comes from the last heartbeat, so it is up to 15 s old.
  Prefer a fresh beat, and treat a stale one as "do not vacuum".
- Credits can *appear* during the window — a bill the EGM's own validator
  accepts, or a game in progress paying out — and zero credits does not
  prove no game is in play. The exposure is therefore the length of the
  vacuum, which is the other reason to keep it short.

**What the run actually does, so its duration can be judged.** It is not a
full `VACUUM`. It reclaims with `PRAGMA incremental_vacuum(200)` — 200 pages
per call, each a transaction of a few milliseconds — and prunes in batches
of 500 rows, stopping at 120 seconds with any remainder left for the next
run. It reclaims **only what pruning has already released**, and retention
keeps most of the database: 72 hours of `machine_events`, 30 days of
everything else.

**At a 12-hour cadence that is a small amount of work.** Each run only
reclaims the rows that crossed their window since the last one — twelve
hours' worth, from 3 days ago for the events and from 30 days ago for the
rest — so the freed page count is small and the run should finish in
seconds. **This has not been timed on gateway hardware**, so treat "seconds"
as the expectation to confirm on the first unit rather than a figure to
design a window around; `db_maintain.py status` reports the freelist the
next run would return, which is the number to watch.

**Why convert at all, when freed pages are reused anyway.** In a steady
state — pruning deleting about as much each day as the poller inserts — the
file levels off at the same size either way, and `INCREMENTAL` costs a
little extra I/O to hand pages back and re-allocate them. The conversion
earns its keep on the **transition**: a database that has been running
unpruned holds a backlog that pruning releases all at once, and without
`INCREMENTAL` that space stays inside the file for good. A 94 MB database
holding eleven days of meters drops to roughly 25 MB once the 72-hour
window applies — but only if it can return the pages. Convert, let it
reclaim, and expect it to take several runs: `incremental_vacuum` stops at
the run's time limit and continues on the next one.

**`enable-auto-vacuum` is the exception, and it is not a scheduled job.** One
full `VACUUM`, once per database, rewriting the whole file: on a 32-bit
gateway that is far longer than §15.7's ten seconds — **measured on the lab
Pi on 2026-11-19: 34.6 s for a 103.6 MB database**, three and a half times
the window a cashout has before the machine locks into a handpay. The
tool refuses to run unless the poller and gateway client are stopped. Do it
with the cabinet **out of service**, where the exposure above does not
apply at all — and note that with the poller stopped nothing is draining the
exception queue either, which §2.2.1 caps at 20 elements and a played
machine fills in roughly eight seconds — after which the host gets
exception `0x70`, buffer overflow, plus a hole in its accounting.

#### When the warning about overdue data fires

A `run` that prunes also reports **acknowledged rows still sitting past their
retention**:

```
ALERT: machine_events still holds acknowledged rows 14h past its 72h
retention. More than 13h over means at least one scheduled run did not
prune them: ...
```

**This is the only age warning the tool raises.** It answers one question —
*why is this row still on my disk?* — and names which of the two possible
answers applies:

| the line says | asks | about |
|---|---|---|
| ACKNOWLEDGED rows *N*h past retention | is the **pruner** failing? | rows the server took, whose window has expired, still on disk |
| rows up to *N*h old, still not acknowledged | is the **drain** failing? | rows the server never took |

A gateway can be perfectly drained and still fill up, which is why the first
exists; it can also be perfectly pruned and still fill up, which is why the
second does.

**There was a second, earlier alert here until 2026-11-18** — spec §6.4 and
§15 ask for an "Unacknowledged-event alert 48 h", and this tool raised one.
It was removed because two thresholds for one question are harder to act on
than one. **What that costs is recorded in MIGRATION-SPEC-AMENDMENTS A48 and
is not nothing**: an undrained row in a 30-day table is now reported at 733
hours rather than at 48, so a drain that fails on the ticket tables alone is
not announced here for about a month. The heartbeat's `sas_link` and the
server's own view of what it has acknowledged are what cover that interval.

**Where the 85 comes from.** Past 72 hours an acknowledged
`machine_events` row can be removed; the job runs every 12 hours; so the
oldest surviving row should be about 84 hours at worst, allowing for a run
delayed while it waits for zero credits. **Still there at 85 and something
is wrong** — and from the disk's point of view it does not matter *why*.
So the line names both causes separately, because they have different fixes:

```
ALERT: machine_events still holds ACKNOWLEDGED rows 14h past its 72h
retention. ... at least one scheduled run did not prune them

ALERT: machine_events still holds UNDRAINED rows 31h past its 72h
retention. These cannot be pruned -- §6.4 keeps an unacknowledged row
whatever its age -- so this is the DRAIN failing, not the pruner.
```

An undrained row is **not** the pruner's to delete and never will be, so
the pruner leaving it is correct. It fills the disk all the same, and
nothing will reclaim it until the server takes it. One merged line would
send somebody to the timer when the drain is down, or the reverse.
**Nothing other than these two warrants a warning.**

**The retention clock starts when the server acknowledges a row, not when
the row was created.** That is the rule, and it decides what each of the two
lines above can claim.

The gateway is the server's backup of last resort, so a row is held for its
window from the moment the server took responsibility for it. **A row
drained late is therefore kept longer than its own age, never shorter**: a
ticket that printed 40 days ago but was acknowledged yesterday is kept
another 30 days, and is not overdue. That is the safe direction for a
backup, and it is deliberate.

Which means **an undrained row is not "past its retention" — its retention
has not started.** So that line does not claim one. It reports the row's
**own age**, says the window has not yet applied, and names the drain:

```
ALERT: machine_events holds rows up to 86h old that the server has still
NOT acknowledged. Their retention has not even started -- it begins at the
acknowledgement, so the 72h window has not yet applied to them -- and §6.4
forbids deleting them meanwhile. ... This is the DRAIN failing, not the
pruner.
```

It is reported at the same age threshold all the same, because it occupies
the disk exactly like any other row and nothing will reclaim it until the
server takes it. **The overdue measurement itself is always through the
acknowledgement**; a row's own age is used only where there is no
acknowledgement to measure from, and is never dressed up as a retention
breach.

**A gateway that has never drained anything says nothing about undrained
rows.** Without a server link every row is undrained forever, by design, so
the warning would fire on every run of every bench gateway — which is how a
warning gets ignored. `--db-size-warning-mb` is what speaks about that
machine's disk.

#### Why this one is not in the same class as the pool-age alert

Both print `ALERT:`, and that is where the resemblance ends. The difference
is whether the gateway keeps doing its job, and a server implementation
should not treat them alike:

| | if it is ignored |
|---|---|
| **pool age stale** (`--pool-age-alert-hours`) | **Nothing stops.** Dispensing is never blocked. It means validation numbers have not been recycled or replaced — a hygiene and design-choice matter, not a functional one. |
| **retention overdue**, left until the partition fills | **The gateway stops collecting data.** `_safe_commit()` fails on `SQLITE_FULL`, prints a fault, and **the row is not saved**. Nothing is ever deleted to make room, by design. |

That second row is the whole point. Technical v3 §5.9 states the
consequence directly: if the event-write path does not handle a full
partition explicitly, *"the gateway silently stops buffering and the
original no-buffer defect is back."* A disk that fills therefore undoes the
reason this gateway exists, and the overdue-retention warning is the
earliest notice that the mechanism meant to prevent it has stopped running.

So: pool age is a note to act on when convenient. Overdue retention is a
countdown.

**Why 13 hours, and it is derived rather than chosen.** The job runs every
12 hours, so a row still present 13 hours past its window means **at least
one scheduled run did not prune it** — the extra hour covers the timer's
`RandomizedDelaySec` and a run that stopped at its own 120-second ceiling.
Anything less would fire on a run that has simply not come round yet.

**Each table is measured against its own window**, because they do not grow
alike. A single threshold would either complain constantly about the ticket
tables or never fire on the events, so there is one age per type:

| table | retention | warns after |
|---|---|---|
| `machine_events` | 72 h — the fast one | **85 h** |
| every other drained table | 720 h (30 days, for disaster recovery) | **733 h** |

Since 2026-11-18 "every other drained table" means all of
`ticket_out_history`, `ticket_in_events`, `ticket_in_completions`,
`handpay_queue`, `aft_transfer_completions`, `interrogations`,
`stream_gaps`, `poller_lifecycle`, `lab_auto_actions`, and the four that
gained a `synced_at` that day: **`credit_samples`, `poll_errors`,
`pool_fills`, `host_requests`**. Before that those four had no window at
all and nothing could ever bound them.

**`synced_at` is not a local pruning marker — it puts a table on the wire.**
`drain_tables()` ships anything with both an `id` and a `synced_at` that is
not in `NEVER_DRAINED`, and pruning *requires* draining, because the rule is
*delete what the server acknowledged*. A table that does not drain is never
acknowledged and so never pruned, whatever window it is given. That coupling
is what decides which tables have the column:

| table | has `synced_at`? | pruned? | why |
|---|---|---|---|
| `meters_current` | yes | **no** | one row replaced in place. Held off the wire by `NEVER_DRAINED` — it is the baseline a restart reads to recognise a RAM clear |
| `sas_link_status` | no | no | one row replaced in place, and no `id` either |
| `machine_epochs` | no | no | a gateway carried between cabinets needs **every** epoch it ever recorded to place a row that drains weeks later |
| `interrogation_games` | no | no | child rows of `interrogations`; they belong to their parent, not to a window |
| `validation_pool` | **no** | **no** | see below |

**Why `validation_pool` is not pruned, although it was asked for.** It has
no `id`, so neither the drain nor the pruner can address a row. And a
720-hour window would delete validation numbers the server issued and still
believes this gateway holds — **including available ones**, which on a quiet
cabinet can easily sit unused for thirty days. That costs ticket-printing
capacity, and a cabinet that cannot print a ticket pays by hand, which is
the defect this gateway exists to remove. Nobody would be able to say where
the numbers went, either: the server issued fifty and the gateway would
report fewer. The table is a few hundred rows, so there is nothing to
reclaim by it.

**`meters_history` is on this schedule too, since 2026-11-18**, and on the
**long** window since 2026-11-19. It carries a `synced_at`, it drains to the
server, and `db_maintain` prunes it **720 hours after the server
acknowledges each row** — the same window as the ticket tables, warning at
**733 h**. Its first 72 hours were inherited from the years it sat inert in
`NEVER_PRUNED`, never chosen for a table that drains; meter history is
disaster-recovery material like everything else.

That is what bounds the database in `--mode append`, and it bounds it hard:

| | |
|---|---|
| meter history kept | 720 h (30 days) after acknowledgement |
| at the lab's measured idle rate (~8.5 MB/day) | **≈ 264 MB**, then level |
| mechanism | ordinary `--prune-acked`; no second rule, no age cap |

So append mode does **not** have to be given up to keep the file small —
though at 30 days "small" means a quarter of the 500 MB warning rather than
a twentieth of it, and `--db-size-warning-mb` stops being a formality.
Every sample is kept at full per-poll resolution for a month, the server
has them, and the gateway reclaims the space once it does. The file levels
off because deletions match insertions and SQLite reuses the freed pages —
it does not shrink, and does not need to.

**It is pruning that does this, not vacuum.** Vacuum only returns to the
filesystem what pruning has already released, and on flash a gateway is
better off reusing those pages in place than handing them back and
re-allocating them.

**The one case where nothing bounds it: no server taking the rows.** Pruning
deletes only what has been acknowledged, so a gateway with no link — a bench
unit, or a long outage — acknowledges nothing, prunes nothing, and grows at
the full append rate. That is deliberate: *disk is recoverable and a deleted
unacknowledged row is not.* `--db-size-warning-mb` is the backstop, and
`--mode ring` is the alternative for a unit that will never have a server.

**What this costs, and it is a real transfer of risk.** Before this change
the gateway kept every meter sample for as long as it ran, so it was the
only copy and it never lost one. Now a row is dropped 72 hours after the
server took it, which means **after 72 hours the server's copy is the only
copy.** For meters the gateway has stopped being the backup of last resort.
If the server is restored from a backup older than that acknowledgement, the
meter history in between is gone from both sides. The drained tables keep
their 30-day window and are unaffected; this applies to `meters_history`
alone.


Two things it deliberately does not do. It is **silent when pruning is off**
— with no `--prune-acked` nothing is deleted by design, so every old row
would be "overdue" and the line would fire on every run, which is how a
warning gets ignored. And it **never counts an unacknowledged row**, however
old: that row is not the pruner's to delete, and blaming the pruner for a
drain failure would point at the wrong thing.

## 5. `saspy` — the library itself

### 5.1 What it's for, in plain terms

The example scripts above cover common cases, but at some point you'll
want to write your own program — a real polling service, an
integration into some other system, whatever your project actually
needs. `saspy` is what you build that on. It knows how to construct
and parse SAS frames correctly, handle timeouts and checksums, and
expose the machine's answers as ordinary Python objects. You do not
need to understand the wire protocol to use it — that's the point of
the library — but this section explains enough of it that the API
makes sense, and goes further for anyone who does need the detail.

### 5.2 Minimal example

```python
from saspy.client import SASClient
from saspy.serial_port import open_serial_port
from saspy.transport import SASTransport

serial_port = open_serial_port("/dev/ttyUSB0", baudrate=19200)
transport = SASTransport(serial_port)
client = SASClient(transport, address=1)

exception_code = client.general_poll()
meters = client.send_meters_10_through_15()
print(meters.total_coin_in, meters.games_played)
```

Or, if you already have a config file (§3.4):

```python
from saspy.config import connect_from_config

client = connect_from_config("gateway.ini")
meters = client.send_meters_10_through_15()
```

### 5.3 What each piece does

- **`SASClient`** — the object you actually call methods on. One
  method per implemented long poll (`send_meters_10_through_15()`,
  `send_gaming_machine_id()`, `send_sas_version_and_serial()`,
  `send_enabled_features()`, plus the AFT and ticket-validation long
  polls — see the class itself for the full current list, since it
  grows over time). Each returns a frozen dataclass from
  `saspy/models.py` with named, typed fields — never a raw dict or
  tuple of bytes.
- **`SASTransport`** — owns the actual bytes-on-the-wire exchange:
  sending a poll with the wakeup bit correctly set, reading back either
  a fixed-length or length-prefixed response depending on poll type,
  and enforcing a single-flight lock so two threads can never have
  their writes interleaved mid-exchange (an in-flight poll is never
  interrupted — see the ACK-atomicity note in the module docstring).
- **`open_serial_port`** — a thin wrapper around `pyserial` returning
  something `SASTransport` can use. Kept as a separate module so the
  rest of the library never has a hard dependency on `pyserial` —
  useful if you're testing protocol logic against a fake port.
- **`GatewayConfig` / `load_config` / `save_config` /
  `connect_from_config`** (`saspy/config.py`) — the config file layer
  described in §3.4.
- **Exceptions** (`saspy/exceptions.py`) — `SASError` is the base class
  everything else inherits from, so `except SASError` catches anything
  the library can raise from a poll. More specific subclasses:
  `SASTimeoutError` (no/incomplete response in time),
  `SASChecksumError` (CRC didn't match), `SASAddressMismatchError`
  (response came from a different address than expected),
  `SASEncodingError` (malformed BCD/ASCII field in a response),
  `SASPortCapabilityError` (the serial port/driver couldn't do
  something the protocol needs — see §5.6).

### 5.4 The wakeup bit, briefly

Every poll to a machine needs to mark the first byte as "this is a new
poll starting" versus "this is a continuation." SAS hardware does this
using mark/space parity on that one byte — a physical-layer signal, not
a data byte. `SASTransport.write_with_wakeup()` handles this for you;
you never need to touch parity settings directly through the normal
`SASClient` API. The one thing worth knowing: this requires a serial
port/driver that actually supports mark/space parity. Most real
USB-to-RS232 and RS485 adapters do; some virtual or exotic ports don't,
and a port that can't is checked for at open rather than at first write
— see §5.6, including the case that check cannot detect.

### 5.5 The polling floor

`SASTransport` paces every message it sends. SAS 6.02 §2.3.3:

> "The host may not issue **general polls or long polls** to any single
> gaming machine at a rate faster than once per 200 ms. The slowest
> allowable polling rate is 5000 ms."

Both kinds, counted together, against one machine — so a meter sweep that
interleaves heartbeat general polls between its long polls pays for both out
of one budget. That is how this came to be broken: a 22-exchange sweep with a
heartbeat after every exchange measured 0.616 s on the lab EGT, which is 44
messages **14 ms apart, fourteen times over the floor**. Trimming the sweep
made it worse, not better — the untrimmed 73-exchange sweep sat near 159 ms
and was nearly compliant by accident.

§12.2 relaxes the floor, and only this far: *"the polling rate can be
increased to 40 ms in order to better approximate real time reporting."*
14 ms breaches that too, and the relaxation is one with nothing to buy:
§12.3 delivers **at most one event per poll**, so 200 ms already allows five
events a second against a measured play rate near 0.85. Polling faster cannot
raise the event rate above what the machine generates; it only spends gateway
CPU, which on the 32-bit Class A units is the scarce resource.

```python
SASTransport(port, min_poll_interval=0.2)   # the default
SASTransport(port, min_poll_interval=0.04)  # §12.2's RTE relaxation
SASTransport(port, min_poll_interval=0)     # simulated ports only
```

The interval is measured from the **start of one send to the start of the
next**, because §2.3.3 says "the polling rate does not include the gaming
machine response time or the inter-byte delay time". An exchange whose reply
already took 150 ms therefore waits 50 ms more, not another full interval.

`sql_poll_logger.py` exposes it as `--min-poll-interval`. Raising it is the
interesting direction: the ceiling is 5000 ms and the general poll must stay
inside it, so `--min-poll-interval × (--heartbeat-every + 1)` has to remain
under 5 s.

One consequence worth knowing: under RTE a long poll can be pre-empted by an
event (§12.3) and reissued (§12.4), and with pacing each retry now costs a
poll slot. A long poll pre-empted repeatedly therefore runs out of time before
it runs out of retries, and says so — rather than decaying into `got 0/2
bytes before timeout`, which names neither the pre-emption nor the events
that were collected along the way.

### 5.6 `SASPortCapabilityError`

If the underlying port rejects the parity change the wakeup bit needs,
`saspy` raises `SASPortCapabilityError` (a subclass of `SASError`)
rather than letting a raw `OSError`/`termios.error` escape. If you hit
this, it means the specific port/driver you're using can't do
mark/space parity — this is a hardware/driver limitation, not a bug to
patch around in your polling code. Try a different adapter, or confirm
with your adapter's documentation that RS485/RS232 parity control is
actually supported.

`open_serial_port()` probes this **at open time** rather than waiting
for the first write, so the error names the adapter instead of arriving
mid-poll disguised as silence. That distinction is worth the paragraph:
an adapter that cannot carry the wakeup bit produces timeouts, and
timeouts read as "wrong address" or "bad wiring" — the two things
everyone checks first, and neither of which is wrong. Every tool in
`examples/` inherits the earlier, accurate failure for free.

**What the probe cannot tell you.** It catches a driver that *refuses*
mark/space parity. It cannot catch one that accepts the setting and then
ignores it — Linux ptys do exactly this, and some USB bridges do too.
No software on the host side can distinguish that from a working port;
confirming the 9th bit is physically on the wire takes a second listener
or a scope. So read a clean open as "the driver did not refuse", not as
"the wakeup bit is reaching the machine". If polls still time out with
the address and wiring confirmed, the adapter is still a suspect, and
the fastest way to settle it is a known-good adapter.

A loopback or simulator rig (a pty pair, for instance) can opt out with
`open_serial_port(..., require_wakeup_capability=False)`. That is for
bench harnesses only — against a real machine the probe is the thing
standing between you and an afternoon of chasing the wrong fault.

### 5.7 What's implemented vs. not, and multi-version SAS

This library targets SAS 6.02, and was built and verified against the
6.02 spec. SAS is designed to be substantially backward compatible —
6.0 and 6.01 EGMs generally speak the same general-poll and long-poll
framing this library implements. In practice, whether a given older
machine answers a specific long poll correctly depends on that
machine's own firmware, not on this library. `send_sas_version_and_serial()`
(long poll `0x54`, used by `commission_gateway.py`) is the
recommended way to find out what a given machine actually claims to
speak before assuming everything here applies. Treat any specific
poll's behavior against a 6.0 or 6.01 machine as something to verify
against that machine, not something this library guarantees.

The full current set of implemented long polls is best read directly
from `saspy/client.py` and `tests/test_client.py` (private repository), since it's the part
of this project most likely to grow; this manual won't try to keep a
duplicate list in sync.

### 5.8 `legacy/` is not a tool

`legacy/` here carries one file: `meter_snapshot.py` exactly as it stood
before the probe table was added, with its own `README`. It is kept
because every survey taken between 2026-10-27 and 2026-11-05 was taken
with THAT version, and a snapshot can only be read against the tool that
wrote it. It is not maintained and not a second implementation to build
against.

The Python 2 predecessor this project was cleaned FROM is **not** in this
repository, deliberately. Publishing it would weaken the clean-room
separation that makes the frozen `ozgureylem/saspy` a credible reference
for what was written from the specification rather than from the earlier
code.

---
## 6. Structuring a SQL layer around a poller: step by step

`sql_poll_logger.py` (§4) is a complete, runnable example of everything
in this section — read this alongside that file, not instead of it.

### 6.1 Why persist anything at all

A poller that only prints to the screen is fine for a five-minute
check. The moment you want any of the following, you need storage:
a history longer than your terminal's scrollback, the ability to
answer "what did coin-in look like over the last six hours," survival
across a restart, or eventually feeding data to something else (a
dashboard, a central server, an alerting rule). SQLite is the right
starting point for all of this on a single gateway: it's a single file,
needs no server process, ships in Python's standard library, and is
more than fast enough for one machine polling every few seconds.

### 6.2 The simple version: one table, one script

At the simplest level, the pattern is three steps, run in a loop:

1. Poll the machine.
2. If it succeeded, insert the result as a new row.
3. If it failed, don't crash — log the failure and try again next
   cycle.

That's the entire shape of `sql_poll_logger.py`'s `poll_and_log()`
function (`examples/sql_poll_logger.py:63`). If you're adapting this
for your own project, this is the function to copy and change: swap
`send_meters_10_through_15()` for whichever poll(s) you actually care
about, and change the `INSERT` to match.

### 6.3 Schema design principles (and the concrete schema)

A few decisions worth making deliberately, illustrated by
`sql_poll_logger.py`'s schema:

```sql
CREATE TABLE IF NOT EXISTS meters_current (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    polled_at TEXT NOT NULL,
    -- PRIORITY_METER_COLUMNS lead every other meter column, in this
    -- exact order -- the meters actually watched day to day, ahead of
    -- the long tail of redundant/secondary reads. Column *position*
    -- only: none of these are new polls, they're the same LP 0x0F/0x20/
    -- 0x2F fields TICKET_METER_COLUMNS etc. already read, just moved to
    -- the front of the row.
    total_coin_in INTEGER,
    total_coin_out INTEGER,
    total_cancelled_credits INTEGER,
    total_jackpot INTEGER,
    sm_total_dollar_value_of_bills INTEGER,
    games_played INTEGER,
    ticket_in_cashable_cents INTEGER,
    ticket_in_cashable_count INTEGER,
    ticket_out_cashable_cents INTEGER,
    ticket_out_cashable_count INTEGER,
    ticket_in_restricted_cents INTEGER,   -- "promo ticket in": SAS calls restricted tickets "promotional" (see ValidationType)
    ticket_in_restricted_count INTEGER,
    ticket_out_restricted_cents INTEGER,  -- "promo ticket out"
    ticket_out_restricted_count INTEGER,
    -- ... and north of 245 more meter columns, generated (not
    -- hand-typed) from ALL_METER_FIELDS in sql_poll_logger.py -- see
    -- that name for the full, current, authoritative list; this manual
    -- won't try to keep a duplicate of a list that size in sync by
    -- hand. In their original relative order (unaffected by the
    -- reordering above): the rest of LP 0x2F, LP
    -- 0x18/0x19/0x1C/0x1E/0x2D/0x4F, (unless --skip-last-accepted-bill-poll)
    -- LP 0x48, (unless --skip-full-meter-sweep) every other single-meter
    -- long poll this client implements, (unless --skip-table-c7-sweep)
    -- essentially the rest of Table C-7 via chunked LP 0x6F reads, and
    -- (unless --skip-validation-meters-sweep) LP 0x50 for each of the 12
    -- validation types -- 259+ columns total, deliberately including
    -- several that read the same underlying counter as total_coin_in
    -- above through an entirely independent long poll.
    -- meters_history has the identical column set (same generation).
);
```

**A word on column order and existing databases**: `CREATE TABLE IF NOT
EXISTS` is exactly that — a no-op against a `gateway.sqlite3` file that
already has a `meters_current`/`meters_history` table from before this
reordering. SQLite doesn't reorder columns in place. If you have a
database from an older version of this tool and want the new column
order, that's a one-time manual migration (recreate the table, copy
rows across by column name, not position) — nothing here does that for
you automatically, deliberately, for the same reason this tool never
deletes rows on its own (§6.3, `synced_at` discussion): schema
migrations on a database something else may depend on are a decision
for whoever owns that database, not this tool's to make silently.

```sql
CREATE TABLE IF NOT EXISTS poll_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    poll_name TEXT NOT NULL,
    error_type TEXT NOT NULL,
    message TEXT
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
    UNIQUE(validation_number, ticket_date, ticket_time)
);

CREATE TABLE IF NOT EXISTS ticket_in_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL,
    amount_cents INTEGER,
    parsing_code INTEGER,
    validation_data_hex TEXT,
    synced_at TEXT
);

CREATE TABLE IF NOT EXISTS ticket_in_completions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL,
    machine_status INTEGER,
    amount_cents INTEGER,
    parsing_code INTEGER,
    validation_data_hex TEXT,
    synced_at TEXT
);

CREATE TABLE IF NOT EXISTS validation_pool (
    validation_number INTEGER PRIMARY KEY,
    validation_system_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'available',
    issued_at TEXT,
    assigned_at TEXT,
    assigned_amount_cents INTEGER
);

-- One row per ticket-in cycle, correlating the two tables above.
-- DROP+CREATE, not IF NOT EXISTS: a view holds no data, so recreating it
-- costs nothing and an older database picks up the current definition --
-- exactly the migration problem a *table* would have.
DROP VIEW IF EXISTS ticket_in_history;
CREATE VIEW ticket_in_history AS ...
    -- inserted_at, validation_number, amount_cents,
    -- completed_at, machine_status, outcome, event_id, completion_id
    -- (full definition in sql_poll_logger.py's SCHEMA, with comments)
```

`issued_at` is set by `seed_validation_pool()` to when a row entered the
pool — this reference tool's stand-in for a real server recording when
it minted a batch. It's what the pool-age check (§4.4, spec V2
§7.4) reads; a hand-inserted real number with no batch info recorded
leaves it `NULL`, which the age check treats as unknown rather than
brand-new or infinitely old.

- **Split "current" from "history."** Almost every consumer of this
  data only ever wants the latest value — a dashboard tile, a health
  check, an operator screen. Forcing that consumer to run
  `ORDER BY polled_at DESC LIMIT 1` over a growing log table is solving
  an easy problem the hard way. `meters_current` is a single row
  (`id` is constrained to always be `1`; each poll does an
  `INSERT OR REPLACE`), so reading "the current value" is the cheapest
  query SQLite can do. `meters_history` exists separately, purely for
  "what happened over time" questions — trend, diagnostics, audit.
- **Bound the history table, and decouple how often it's written from
  how often the machine is polled.** In `ring` mode,
  `meters_history` is capped at a fixed row count (oldest evicted —
  see the ring-buffer delete below) and written on its own timer, not
  every poll cycle. Polling every few seconds does not have to mean
  writing every few seconds — those are two different concerns
  (freshness of the current value vs. depth/resolution of the
  history), and conflating them either polls too slowly or writes too
  often. §6.7 explains why this specific split matters for this
  project's hardware.
- **Capture bursts of full resolution around anomalies, not all the
  time.** A meter decrease, a failed poll, or an explicit signal from
  calling code — these are exactly the moments a coarse, decoupled
  cadence would otherwise blur together, and exactly the moments worth
  seeing at full resolution. Reacting to them with a short burst of
  every-poll writes (see `sql_poll_logger.py`'s `burst_count`) gets the
  diagnostic value of dense logging without paying for it continuously.
- **Separate the error log from the data table.** `poll_errors` exists
  so a failed poll never has to be encoded as, say, a row of nulls in
  a meters table — a null there would be genuinely ambiguous (did the
  machine report zero, or did the poll fail?). Keeping failures in
  their own table with the exception type and message keeps the meters
  tables clean and makes "how often is this failing, and how" its own
  easy query.
- **Store a timestamp you generate, not one you trust the machine to
  give you.** `polled_at`/`occurred_at` are set by the poller
  (`utc_now()`, UTC, ISO 8601) at the moment of the exchange, not
  parsed out of the SAS response — this is when you need to know it
  happened, and it's consistent even against machines that don't
  report their own clock.
- **A cumulative meter and its event table are not the same data, even
  when they cover the same thing.** `meters_current`/`meters_history`'s
  `ticket_in_*`/`ticket_out_*` columns are the machine's own running
  totals (LP 2F — see §4); `ticket_in_events`/`ticket_out_history`
  are one row per transaction. Both are worth keeping: the cumulative
  meter is what you'd reconcile against (does the machine's own count
  agree with what we captured?), and it's polled/written on exactly the
  same cadence/rollover logic as every other meter column — any one
  meter poll failing (not just LP 0x0F/0x2F; see §4.4) aborts that
  cycle's write for all of them rather than saving a row that's fresh in
  some columns and stale or missing in others.
- **Identity, not position, decides what counts as a duplicate.**
  `ticket_out_history` is read two different ways — a non-destructive
  startup walk by buffer position, and a live, destructive drain
  triggered by an exception — and both can legitimately observe the
  same physical ticket. Buffer position isn't a stable identity (it's a
  ring; the same slot gets reused), so the table's `UNIQUE` constraint
  is on the ticket's own identity (validation number, date, time)
  instead, and every insert uses `INSERT OR IGNORE`. Reach for this
  whenever more than one path can produce the same logical row —
  deduping on a source-specific detail like position or sequence number
  looks reasonable right up until two sources disagree about what that
  detail means.
- **Only the event stream drains; meter history never does.**
  `poll_errors`, `ticket_out_history`, `ticket_in_events`, and
  `ticket_in_completions` are this example's event stream — real,
  per-occurrence records a future sync process is meant to eventually
  acknowledge and clear (see §6.6 for the general `synced_at` pattern).
  `meters_current` and `meters_history` deliberately carry no
  `synced_at` column at all — they're a local diagnostic buffer, not a
  queue, and there's nothing for a sync column to mean on a table
  that's read in place and never drained. The distinction is what a
  row *means*, not which table it happens to live in: a meter reading
  is a snapshot you can afford to lose (another poll gets you a fresh
  one); a ticket event is the only record that a specific thing
  happened at a specific time, and losing it is not recoverable by
  polling again.
- **A table with `synced_at` and nothing consuming it yet is still
  correct.** `ticket_out_history`, `ticket_in_events`, and
  `ticket_in_completions` carry the column even though this reference
  tool has no real drain process to ever set it — see §4.4. That's
  deliberate, not premature: the column is what makes the eventual,
  correct cleanup query obvious and safe (`DELETE ... WHERE synced_at
  IS NOT NULL`), and its absence is what would make "just cap it at N
  rows" look like the only available option. Add the column for what a
  table *is* — here, an audit-style event log — not only once
  something exists to populate it.
- **Two related events don't need a shared table — correlate them in a
  view instead.** `ticket_in_events` (exception `0x67`, an insertion)
  and `ticket_in_completions` (exception `0x68`, how that cycle ended)
  are about the same underlying ticket, but SAS issues no transaction
  ID tying one to the other — no sequence number, nothing but the
  validation number itself, and even that is absent when a completion
  comes back `FF`. Bolting them into one table would invite treating
  adjacent rows as related when they might not be (two tickets
  inserted in quick succession), and would freeze a best-effort guess
  into stored data. The shape that keeps both properties is two
  independent append-only logs *plus* the `ticket_in_history` view over
  them (§4.1): the tables stay the literal record of what each
  exception reported, and the correlation lives somewhere it can be
  redefined without a migration. Rule of thumb: derive what you
  inferred, store only what you observed.
- **A table you spend from needs a status column; a table you only
  observe doesn't.** Every other table here is written by the poller
  and read by someone else. `validation_pool` is the opposite: this
  tool is the one *consuming* it, one row at a time, and once a row is
  spent it must never be handed out again — that's a correctness
  requirement, not a convenience. `status` (`available` → `assigned`)
  is what enforces that, and rows are never deleted even after they're
  spent, so the table stays its own audit trail of every number this
  gateway has ever issued. This is the same shape as a job queue or a
  ticket-lock table in any other system: whenever "pick the next one
  and never reuse it" matters, reach for a status column before reaching
  for `DELETE` or an external tracking structure.

### 6.4 Running and verifying it

```
python3 examples/sql_poll_logger.py gateway.ini --cycles 3 --seed-validation-pool 10
sqlite3 gateway.sqlite3 "SELECT * FROM meters_current;"
sqlite3 gateway.sqlite3 "SELECT * FROM meters_history;"
sqlite3 gateway.sqlite3 "SELECT * FROM poll_errors;"
sqlite3 gateway.sqlite3 "SELECT * FROM ticket_out_history;"
sqlite3 gateway.sqlite3 "SELECT * FROM ticket_in_events;"
sqlite3 gateway.sqlite3 "SELECT * FROM ticket_in_history;"
sqlite3 gateway.sqlite3 "SELECT * FROM validation_pool;"
```

`--cycles 3` gives you a short, bounded run to confirm rows are landing
correctly before committing to a long unattended run. `meters_current`
should show exactly one row after this. In the default `ring` mode,
`meters_history` will also show just one row from a short run like
this — the first poll always writes a baseline, and the next write
isn't due for another `--history-interval` seconds (60 by default), so
three cycles a few seconds apart isn't enough to see a second one. Add
`--mode append` to this command (or lower `--history-interval`) if you
want to confirm every poll is landing a history row while you're
testing. If you don't have the `sqlite3` CLI installed,
`python3 -c "import sqlite3; print(sqlite3.connect('gateway.sqlite3').execute('SELECT * FROM meters_current').fetchall())"`
works just as well.

`ticket_out_history` should show rows from the very first cycle (the
startup backfill runs before the poll loop even starts) if the machine
has printed any tickets recently. `ticket_in_events` will only show
rows if you actually feed a ticket into the machine while the tool is
running — three quick cycles with nothing inserted is expected to leave
it empty, and that's not a failure. `validation_pool` should show 10
`available` rows immediately (seeding happens at startup, before the
loop) with random test numbers, not real ones — cash out from the
machine while the tool is running to see one flip to `assigned`.

### 6.5 Adapting this for stress testing across multiple gateways/environments

The pattern scales sideways easily: each gateway gets its own
`gateway.ini` (via `commission_gateway.py` or hand-written) and its own
`--db` path, e.g. `--db lab1.sqlite3`, `--db lab2.sqlite3`. Nothing in
the schema or the script assumes there's only one gateway in the world
— the isolation is just "one process, one config, one database file"
per machine under test, which also means one gateway misbehaving
(crashing, filling its disk, hitting the machine too hard) can't affect
another test running in parallel. If you want a single combined view
across several lab machines' results, that's a job for a separate
script that reads several `.sqlite3` files (or use SQLite's
`ATTACH DATABASE`) rather than trying to make the pollers write to a
shared database directly — keeping each poller's writes local avoids
needing any network/locking coordination between them just to log
data.

### 6.6 A note on designing for eventual central sync — and what should never drain

At some point, data in these per-gateway SQLite files needs to get to
a central place — a server, a shared database, wherever the wider
project's architecture consumes it. This manual deliberately doesn't
specify that architecture: it's covered in the project's own internal
planning documents, which are being shared with the team separately.

What's worth knowing here, generically, is the shape of the pattern:
a table that's actually a queue of things to acknowledge — this
example's `poll_errors`, `ticket_out_history`, and `ticket_in_events`
are all one; the wider project's own event stream is another — can
carry a `synced_at` column, left `NULL` until a sync process marks a
row handled. That gives any future sync process a cheap, obvious query
(`WHERE synced_at IS NULL`) to find unacknowledged rows, without the
local poller needing to know anything about how or where syncing
happens, what transport it uses, or how often it runs. That separation
of concerns — the poller's only job is "poll reliably and log
everything, including failures"; a sync process's only job is "move
rows somewhere and mark them synced" — is the one piece of
forward-looking design here worth carrying into whatever you build
next. It also settles what a local disk-pressure problem should do:
nothing, on its own. Freeing space by deleting unsynced rows means
guessing that a row won't be needed — a guess only the sync process
(or a human, deliberately) is in a position to make correctly. The
poller's job under pressure is to fail loudly (§4.4's `_safe_commit()`)
and optionally warn early (`--db-size-warning-mb`), not to pick which
records to keep.

That pattern belongs to the event stream specifically, and *only* the
event stream. It's deliberately not on `meters_current` or
`meters_history` (§6.3): meter data is a local diagnostic buffer read
in place, not a queue of things waiting to be collected and cleared
elsewhere — it never drains, so a `synced_at` column on it wouldn't
have anything true to mean. Reaching for the same "add a sync column"
instinct on every table is the mistake to avoid here; whether a table
needs one depends on whether anything downstream is actually supposed
to acknowledge and clear its rows.

### 6.7 Why meter history is a ring buffer, not a log, in production

The append-everything version of this pattern (`--mode append`) is
exactly right for a lab machine or a bounded stress-test run: you want
every sample, the disk is ordinary SSD or a dev machine's own storage,
and the run has a known end. It stops being right the moment the
target is a production deployment on constrained hardware — which,
concretely, is what a lot of this project's gateway fleet actually is.

A meaningful share of the gateways this software will run on are
retained 32-bit units booting and running from flash storage, not SSD.
The concern there is not disk space — it's **write endurance**. Flash
storage wears out after a bounded number of write cycles per cell, and
an unbounded per-poll `INSERT` — one new row every few seconds,
forever — hits that wear limit well before it hits any capacity limit.
SQLite's write-ahead log (WAL) mode makes this worse, not better: each
logical write typically touches more physical flash than the row
itself would suggest, since WAL journals the change before it's
checkpointed into the main database file.

Two changes together remove this: a **capped ring buffer** for
`meters_history` (a fixed number of rows, oldest evicted — so the table
never grows, and total lifetime writes are bounded by the poll count
divided by however sparse the write cadence is, not by how long the
gateway has been running) and a **write cadence decoupled from the
poll rate** (so "poll every 5 seconds" doesn't imply "write every 5
seconds" — `meters_current` still updates every cycle, cheaply, since
it's always exactly one row being overwritten in place, but
`meters_history` writes only every `--history-interval` seconds by
default). The burst mechanism (§6.3, §4.4) is what keeps this from
losing the moments that actually matter: an anomaly forces a short run
of full-resolution writes exactly when the extra wear is worth paying
for, rather than paying for it on every single poll regardless of
whether anything interesting happened.

If you're setting this up for a lab or stress-testing run on normal
disk, `--mode append` is still there, unchanged, and still the more
useful choice for that job — this isn't "ring mode is correct and
append mode is a bug," it's two different jobs with two different
right answers, and the tool picks the production-shaped one as its
default because that's the deployment more of this fleet will actually
see.

---

## 7. Reading meters directly

### 7.1 Reading one meter by hand

Every meter in Table C-7 is reachable through one long poll, `6F`, which
takes up to twelve meter codes and returns each with its own size byte. So
a single table covers all of them, and nothing here needs a dedicated
command.

From Python the call is `client.send_extended_meters([0x0024])`, which
returns `{0x24: <value>}`. The raw frames below are the same exchange on
the wire, for pasting into `poll_test_tool.py`'s hex box when you want to
read a meter without writing any code.

The frames below are for **address 1**. The CRC is the last two bytes and
depends on everything before it, so changing the address means recomputing
it — paste the frame with the address byte changed and the hex box will
compute the new CRC for you before you send.

#### Meters this machine has been proved to report

Each label below was confirmed by reading a non-zero value off the
machine's own Machine Accounting screen and matching it, to the unit,
against what the gateway reported. Labels are the machine's own wording,
not the spec's.

| | **Total Bet / Total Won** | |
| `0000` | Total Bet (Coin In) | `01 6F 04 00 00 00 00 FD 08` |
| `0001` | Winnings from Paytable (Coin Out) | `01 6F 04 00 00 01 00 25 11` |
| `0022` | Total Won | `01 6F 04 00 00 22 00 7E 18` |
| `001F` | Attendant Paid Paytable Winnings | `01 6F 04 00 00 1F 00 A4 1E` |
| `0019` | Total Non-cashable Played | `01 6F 04 00 00 19 00 74 4A` |
| `001A` | Total Promotional Played | `01 6F 04 00 00 1A 00 1C 60` |
| | **Total In** | |
| `0024` | Total In | `01 6F 04 00 00 24 00 AE 4C` |
| `000B` | Bill In | `01 6F 04 00 00 0B 00 55 EC` |
| `0017` | Cashless In | `01 6F 04 00 00 17 00 64 D0` |
| `002E` | Cashable Electronic In | `01 6F 04 00 00 2E 00 DE B1` |
| `0030` | Promotional Electronic In | `01 6F 04 00 00 30 00 5F BE` |
| `002F` | Non-cashable Electronic In | `01 6F 04 00 00 2F 00 06 A8` |
| | **Total Out** | |
| `0004` | Total Cancelled Credits | `01 6F 04 00 00 04 00 9D 6F` |
| `0003` | Cancelled Credits Paid by Attendant | `01 6F 04 00 00 03 00 95 22` |
| `0018` | Cashless Out | `01 6F 04 00 00 18 00 AC 53` |
| `0032` | Cashable Electronic Out | `01 6F 04 00 00 32 00 EF 8D` |
| `0034` | Promotional Electronic Out | `01 6F 04 00 00 34 00 3F D9` |
| `0033` | Non-cashable Electronic Out | `01 6F 04 00 00 33 00 37 94` |
| | **Voucher In** | |
| `0015` | Voucher In | `01 6F 04 00 00 15 00 D4 E3` |
| `0029` | Cashable Voucher In | `01 6F 04 00 00 29 00 D6 FC` |
| `002B` | Promotional Voucher In | `01 6F 04 00 00 2B 00 66 CF` |
| `002A` | Non-cashable Voucher In | `01 6F 04 00 00 2A 00 BE D6` |
| | **Voucher Out** | |
| `0016` | Voucher Out | `01 6F 04 00 00 16 00 BC C9` |
| `002C` | Cashable Voucher Out | `01 6F 04 00 00 2C 00 6E 82` |
| `002D` | Non-cashable Voucher Out | `01 6F 04 00 00 2D 00 B6 9B` |
| | **Games played / won / lost** | |
| `0005` | Total Games Played | `01 6F 04 00 00 05 00 45 76` |
| `0006` | Total Games Won | `01 6F 04 00 00 06 00 2D 5C` |
| `0007` | Total Games Lost | `01 6F 04 00 00 07 00 F5 45` |
| | **On the machine now** | |
| `000C` | credit display -- total credits | `01 6F 04 00 00 0C 00 5D A1` |
| `001B` | credit display -- non-cashable portion | `01 6F 04 00 00 1B 00 C4 79` |

#### Reading several at once

`6F` takes up to twelve codes in one exchange, which is both faster and
atomic — all twelve come from the same instant rather than from twelve
separate moments. The body is the game number (`00 00` for the machine as
a whole) followed by each code as two bytes, low byte first:

```
01 6F 06 00 00 0C 00 1B 00 8E 91      <- 000C and 001B together
   |  |  |  |  |     |     |
   |  |  |  |  |     |     CRC
   |  |  |  |  |     second code, 001B, low byte first
   |  |  |  |  first code, 000C, low byte first
   |  |  |  game number 0000 = the gaming machine
   |  |  body length, 2 + 2 per code
   |  send extended meters
   address
```

A code the machine does not implement comes back with **size 0** rather
than an error (§7.21b), so an absent meter is reported as absent and the
rest of the poll still answers. That is how the 37 codes this cabinet does
not implement were identified.

#### A denied ticket leaves no meter behind

Table C-7 has no meter for a ticket the host refused. Every ticket-in meter
counts acceptances -- `0015` credits, `0011`/`0035`/`0036`/`0037` quantities
-- and a denial moves none of them, correctly: nothing was credited.

The machine does keep it. Its Voucher In Log records each one as **"Voucher
In Rejected", 0.00 USD**, with the validation data, so the cabinet can be
audited at the cabinet. Observed on an EGT Premier: five consecutive denials
logged as separate entries while every ticket-in meter stayed still.

For a gateway this matters more than it looks. A CMS reconciling redemption
attempts against redemptions **cannot** derive the denials from meters -- the
difference between "no ticket was presented" and "a ticket was presented and
refused" does not exist in the meter data at all. The only SAS-side record is
the host's own: exception `0x67`, the LP `0x70` read, and the LP `0x71`
answer, which is why `sql_poll_logger.py` writes `ticket_in_events` and
`ticket_in_completions` rather than relying on meters.

So a host that denies tickets and does not log its own decisions has
destroyed the only evidence it will ever have. The machine's log is a useful
cross-check, not a substitute: it is per-cabinet, finite, and cleared with a
RAM clear.

There is one retrospective read, and it is one cycle deep. Section 15.12 says
the LP `0x71` response carries "the current status of the most recent ticket
redemption cycle", and §15.12b lets the host ask for it at any time by sending
transfer code `FF` with the amount, parsing code and validation data omitted.
So after a refusal, `0x71`/`FF` still reports that refusal's status byte,
amount and validation data -- the reason included, which the meters could
never give (`8A` redemption disabled reads differently from `8B` validator
failure).

    python3 examples/ticket_history.py /dev/ttyS0 --address 1

reads it at the end of its run. Two limits are worth being blunt about: it
holds exactly one cycle, so the next ticket presented overwrites it, and a
machine that has had a RAM clear or has never been in a redemption cycle
answers `FF`, "no validation information available" -- which is not a
refusal and must not be logged as one. It closes the gap for the last ticket
and for no other, which is why a gateway still logs its own decisions.

#### The accounting identities this machine satisfies

Four relationships hold across every committed capture, and they are worth
knowing because each one turns a collision into a cross-check.

```
0004 = 0003 + 000E + 0010 + 0032 + 0033 + 0034        total cancelled credits
0024 = 0017 + 0015 (+ bills)                          total drop / Total In
0022 = 0001 + 0002                                    total won
0023 = 0003 + 0002                                    total hand paid
```

On the 2026-10-27 capture: `0004` 51,880 = 15,100 + 18,500 + 2,910 + 8,704 +
4,444 + 2,222, against a screen line reading 518.80. `0024` 54,554 = 50,554 +
4,000, against 545.54.

And the one that ties the lot together, whenever the credit meter is empty:

```
Total In - Total Out  =  Total Bet - Total Won
      54,554 - 51,880  =  4,290 - 1,616  =  2,674
```

26.74 held on 42.90 wagered is 62.33%, against the screen's **Machine hold
62.34%**. `tests/test_hardware_vectors.py` (private repository) asserts all of these against
`captures/`.

**`0004` DOES include AFT transfers to the host.** This manual briefly said
the opposite and withdrew the `0004` label on that basis. The claim rested on
a figure of 365.10 that was never read from the machine — it was computed as
`0003 + 000E + 0010` and then written up as an observation. Every capture
contradicts it. The label is restored, and the tests above now assert the
identity so the same mistake cannot be made from arithmetic again.

#### The one mapping that looks obvious and is wrong

`0028` is "Total cashable ticket in", and the screen has a line called
**Cashable Voucher In**. They are not the same figure.

Table C-7 defines `0028` as cashable **including nonrestricted promotional
tickets**. After redeeming 25.00 as cashable and 10.00 as nonrestricted, it
read 35.00 against a screen line showing 25.00. The screen's line is `0029`,
regular cashable ticket in; `0028` has no screen line of its own.

This is worth knowing because the wrong mapping fails silently. It agrees
exactly whenever no nonrestricted ticket has ever been redeemed, which is
most machines most of the time, and then diverges the first time one is --
by precisely the amount nobody is looking for.

The same shape of trap applies on the electronic side, where the screen's
"Promotional" is SAS NONRESTRICTED and its "Non-cashable" is SAS RESTRICTED.
The ticket side uses the same words with the same inversion: `002B`
nonrestricted is the screen's Promotional Voucher In, `002A` restricted is
its Non-cashable Voucher In.

#### What is NOT in the table

Labels are only claimed where there is a photograph behind them. Three
kinds of near-evidence were refused, and the gaps are deliberate:

- **A zero matching a zero.** `0020` and `0021` have read 0.00 on every
  capture against screen lines also reading 0.00. Any zero matches any
  zero.
- **Arithmetic agreement with no screen line.** `0023` satisfies the
  spec's own definition (`0003 + 0002`) exactly, every time, but no screen
  line carrying it was ever seen.
- **Agreement with another SAS response.** `00A0` matched `002E` exactly,
  which is what established that one credit is one cent here — but both
  come from SAS, so neither names the other.

`0002` is the sharpest case: it has equalled `001F` in eight consecutive
readings and moved with it, so they are certainly the same money — but no
screen line naming a jackpot was ever photographed, and knowing what a
meter *equals* is not knowing what the machine *calls* it.

`saspy/constants.py` names all 162 codes from the spec. That is what each
code *should* be. This table is the narrower claim of what this machine
*demonstrated*, and it grows as tests confirm more.

#### Making the next labels possible: distinct amounts

The table grows by matching a meter against a screen line, and the commonest
reason a match cannot be claimed is that two meters hold the same number.
Three meters reading 25.00 against a screen line reading 25.00 name nothing:
any of the three could be that line.

    [meter_fingerprint.py is lab-only and is not in this repository -- see NimaSAS]

reads every C-7 code and reports the groups: every set of meters currently
indistinguishable from each other, the meters sitting at zero (which no
number of further readings can label), and a set of amounts to put through
next that collides with nothing.

That last part is less trivial than it sounds, because every total meter is a
**sum** of component meters. Push 25.00 down two paths and the total reads
50.00, which is itself a thoroughly ordinary meter value. The tidy-looking
repunit set fails the same way: 111.11 + 222.22 is exactly 333.33, so the
total collides with the third component. The amounts the tool prints are
checked against the machine's current values *and* against each other's sums,
which is why they look arbitrary -- 11.11, 33.33, 55.55, 77.77, 99.99,
122.21. Afterwards every meter and every screen line carries a number
belonging to exactly one path.

Bills are the exception and cannot be fingerprinted this way: the
denominations are fixed, so the separation has to come from distinct *counts*
of distinct denominations -- one 10, two 20s, three 50s -- which leaves each
quantity meter unique even though the amounts are round.

The honest caveat: this makes a match *unambiguous*, not *proven*. It removes
the competing candidates; the evidence is still the photograph of the screen
line beside the reading.


### 7.2 Machine settings SAS cannot see, and that look like gateway faults

Two days of ticket testing on an EGT Premier were spent on the gateway when
the cause was in the machine both times. Neither setting is readable over
SAS, so the gateway can only ever report the symptom. Both are recorded here
because each one cost a day.

**Ticket out: `Printer Limit`, the ticket-out ceiling.** At `0.00` no cashout
can ever print. Every CASH OUT becomes a handpay, the machine never issues
exception `0x57`, and so the host is never asked for a validation number --
there is nothing in the SAS traffic that says "the ticket path is closed",
only an absence where `0x57` would be. The symptom is `0x66` then `0x51`
handpay pending with no `0x57` in between.

This was chased through three wrong explanations first: the printer being
absent (it was installed), out of paper (it had paper), and the AFT
available-transfers bit 2 (which reports whether the HOST may transfer funds
onto a ticket, and says nothing about the machine printing its own voucher --
see §7.3). The limit menu answered it in one line.

**Ticket in: the validator's own `Tickets` channel.** A bill validator
enumerates its denominations as channels, and ticket/barcode reading is one
more channel alongside them. With `Tickets: Disabled` the validator reads
inserted paper down the BANKNOTE path, fails banknote validation, and returns
it as exception `0x2B` bill rejected. Section 15.11 only issues `0x67` for a
ticket "in an acceptable condition with a machine readable validation
number", so a `0x2B` with no `0x67` means the barcode was never read at all.

This is separate from the machine's SAS `Voucher in` setting, and from LP
`0xA0` bit 7. Both of those can read enabled -- and did -- while the
validator quietly declines to look for a barcode.

**What to check before blaming the gateway**, in the order that would have
saved the time:

| symptom | look at |
|---|---|
| `0x2B` and never `0x67` | the VALIDATOR's channel list: is `Tickets` enabled? |
| `0x66`/`0x6A` then `0x51`, never `0x57` | `Printer Limit` -- `0.00` closes the ticket path outright |
| `0x51` on amounts above a threshold only | `Jackpot Limit`, `Attendant Limit` |
| ticket in rejected above a value | `Tickets In Limit` |

On EGT, changing most of these requires a RAM clear, which zeroes every
meter. `examples/meter_snapshot.py` before the clear is the only record of
what the machine held; `capture_diff.py` and `soak_report.py` both recognise
a clear rather than reporting it as 160 broken meters, and
`sql_poll_logger.py` opens a new epoch so the history either side of it is
never silently reconciled across the boundary.

### 7.3 `0x74` bit 2 is not "the machine has a printer"

Table 8.2b's available-transfers bit 2 is "Transfer to printer OK", and it is
an AFT statement: whether the host may transfer funds onto a printed ticket,
the transfers metered by `00A8`/`00AA`/`00AC`. It reports nothing about
whether the machine prints its own cashout voucher when a player presses CASH
OUT -- that is `Voucher out` plus the system-validation path, exception
`0x57` with long polls `57` and `58`.

Reading the bit as "no printer available" is a much stronger claim than it
supports, and it sent a real investigation after a printer that was
installed, enabled and loaded with paper.

### 7.4 Taking money off: three different operations

"Cash out" names three things over SAS, and they fail for different reasons.
Mixing them up costs a test session, so they are set side by side here.

| | who starts it | what leaves | tool |
|---|---|---|---|
| **ticket out** | the player presses CASH OUT | paper, validated by the host | `ticket_redeem.py` watches it; the machine prints |
| **player AFT cashout** | the player presses CASH OUT and the machine asks the host | an electronic transfer, within 8 seconds | `host_cashout.py` |
| **host AFT cashout** | the host, at any time | an electronic transfer, no deadline | `aft_cashout.py` |

The first two are the same player action, and on a machine with
cashout-to-host enabled they are not alternatives — they happen **in
sequence**. The machine asks the host first and prints only if nobody
answers in time. Measured on the EGT Premier, with the poller running but
not answering `0x6A`:

```
01:10:54  0x66  cash out button pressed
01:10:54  0x6A  AFT request for host cashout        reissued every 800ms (§8.7)
01:10:54  0x6A  AFT request for host cashout
01:10:54  0x6A  AFT request for host cashout
01:10:54  0x6A  AFT request for host cashout
01:11:04  0x3D  a cash out ticket has been printed  ten seconds later
```

That is §8.7's eight-second host budget run to expiry, then its SOFT-mode
recovery cashing out by the machine's own means. So the player's button is
not a way to bypass the host — it is a way to make the host race a clock,
and a ten-second wait for paper is the signature of a host that let the
clock run out. `Printer Limit` decides only what the fallback *is*; with it
at `0.00` the same timeout ends in a handpay instead.

This is also why `host_cashout.py` still has a job on this cabinet. An
earlier version of this section implied a working printer took the
player-initiated AFT path off the table. It does not.

The third needs no player and no cashout-to-host configuration at all.
Section 8.4: "the gaming machine may perform transfers from the gaming
machine to the host at any time it would otherwise normally allow the player
to cash out." It is a plain long poll `72` with transfer type `80`, and it is
what a CMS does when a session ends.

```bash
python3 examples/aft_cashout.py /dev/ttyS0 --address 1                 # all of it
python3 examples/aft_cashout.py /dev/ttyS0 --address 1 --amount 11.11  # an exact amount
python3 examples/aft_cashout.py /dev/ttyS0 --address 1 --cashable-only # leave the promo
```

Four things about the host-initiated form are worth knowing before the first
run, because three of them look like faults:

- **Status `01`, partial transfer successful, is the success code.** Taking
  everything is expressed as all three amounts set to `9999999999` with
  transfer code `01` (§8.4). The machine transfers what it has, which is by
  definition less than was asked for, so it answers `01`. A host testing for
  `00` alone reads every cashout as a failure.
- **A zero-amount success is correct on an empty machine.** §8.4: "if
  possible the gaming machine should perform a successful transfer for a
  total amount of zero", which is how a host opens or closes a cashless
  session with no credits involved.
- **A pending handpay blocks it.** §8.2 lists "waiting for handpay" among
  the states in which the machine must not lock, and the same states clear
  Table 8.2b's available-transfers **bit 1**, transfer from gaming machine
  OK. A cabinet sitting on exception `0x51` refuses the transfer; clear the
  handpay (`0x52`) first. `aft_cashout.py` reads that bit in pre-flight and
  says so instead of letting `72` fail obscurely.
- **Partial may be refused outright.** §8.4: "a gaming machine is not
  required to allow cashouts from the credit meter of less than the full
  available amount for each type", and Table 8.2b AFT status **bit 1** says
  whether this one does. `--amount` is checked against that bit before
  anything is sent.

One flag is deliberately never set. Transfer flag **bit 3**, "cashout from
gaming machine request", is §8.4's way for the host to "effectively press the
cashout button on the gaming machine": credits above the requested amounts
are cashed out by the machine's own means, which on a cabinet with a working
printer means a printed ticket. It is a useful feature and the exact opposite
of what an electronic cashout is for, so `aft_cashout.py` sends flags `00`.

Restricted credits can leave by this route, and that is worth stating
carefully because an earlier draft of this section overstated it. §8 says
restricted amounts "may only be removed from a gaming machine by methods that
preserve the restricted status of the amounts, such as by transferring
restricted amounts to the host **or printing restricted tickets**. They must
never be cashed out on a normal cashout ticket, from the hopper, or by an
attendant handpay."

So transfer type `80` is *a* legitimate route, not *the* legitimate route. A
**restricted** ticket is equally valid — and the lab machine has done exactly
that, with 29.10 recorded at `002D`, total restricted promotional ticket out.
What is forbidden is a *normal cashout* ticket, the hopper, and a handpay.
The distinction is the ticket's type, not paper versus wire.

### 7.5 A pending handpay blocks everything, and may clear without a key

**Exception `0x51` is not proof of a lockup.** §7.8.1 gives the machine a
handpay *queue*, minimum five entries, and `0x51` reports an **unreported
entry in it** — reissued "every fifteen seconds as long as the entry is in
the queue", until a long poll `0x1B` read acknowledges it. An entry outlives
the lockup it came from: a handpay reset at the cabinet leaves its record
behind, so an unlocked machine taking bets normally can still be reporting
`0x51`. Observed exactly that on the EGT Premier — `0x51` every fifteen
seconds straight through a run of play, on a machine the operator confirmed
was not locked.

The fix is to read `0x1B`, which is also the acknowledgement: §7.8.1 says
"when the gaming machine's response is acknowledged, this entry is marked as
reported or removed from the queue". `sql_poll_logger.py` now does that
automatically on `0x51`; `handpay_clear.py` does it on demand. A second read
of the same entry answers all zeros, which §7.8.1 defines as normal, so two
runs showing an amount and then zero are the queue draining, not the machine
changing its mind.

Not reading it is worse than noisy. §7.8.1: "if the handpay queue is already
full, the oldest handpay record will be lost" — so a host that never issues
`0x1B` starts **losing handpay records** once the sixth one arrives. Money
events, silently dropped.

When a handpay IS live, it locks the cabinet, and the lock is wider than it looks. §8.2 lists
"waiting for handpay" among the states in which the machine must never enter
the AFT lock state, and the same states clear Table 8.2b's
available-transfers bits. So one stuck handpay makes an AFT cashout, an AFT
push and a ticket-out all refuse — each with its own status code naming its
own symptom rather than the cause. A cabinet that appears to have six
unrelated faults usually has this one.

Two long polls, answering different questions:

```bash
python3 examples/handpay_clear.py /dev/ttyS0 --address 1          # what is pending
python3 examples/handpay_clear.py /dev/ttyS0 --address 1 --reset   # clear it
```

`0x1B` (§7.8, Table 7.8) says **what** is pending and is read-only. Its
useful fields are the Level — `80` is cancelled credits, which is what a
cashout that fell back to a handpay looks like — and the **Reset ID**, which
says whether this machine offers a reset to the credit meter as well as the
standard reset.

`0x94` (§7.9, Table 7.9a/7.9b) **clears** it, and answers with a reset code:
`00` reset, `01` unable to reset, `02` not in a handpay condition.

Three things to get right about `0x94`:

- **Exception `0x52` is not long poll `0x52`.** Exception `0x52` reports that
  a handpay *was* reset; long poll `0x52` is Send game N meters. The reset
  itself is long poll `0x94`. An earlier note in this repo said "a `0x52`
  reset", which was loose enough to send somebody firing the wrong poll.
- **Silence is a documented answer.** §7.9: a machine "not configured for
  remote handpay reset ... must ignore long poll 94". So an unconfigured
  cabinet times out, and a timeout means the feature is off at the machine —
  not that the reset failed. Reset code `01` is the other thing: the feature
  is on and the machine declined.
- **The reset code does not say where the money went.** §7.9's note: where
  the W2-G Reset To Credit Meter function has been enabled by long poll
  `0xA8`, `0x94` "will reset the handpay to the credit meter" — the money
  comes back as credits instead of being paid out. Code `00` is returned
  either way, so `handpay_clear.py` reads the Reset ID first and the meters
  either side, and reports which outcome actually occurred from the credit
  delta rather than from the code.

Amount units are a trap in Table 7.8 and not a bug in the tool: the amount is
in cents only if some part of the handpay came from a progressive, and in SAS
accounting denom units otherwise. The machine does not say which, so the tool
states the unit and declines to convert when it cannot know.

### 7.6 Which tools take a config file, and which take a port

One tool reads a `gateway.ini`. Every other tool that talks to a machine
takes the device path and `--address` directly. That asymmetry has cost time
in **both** directions on this project — a poller invoked without the config
it needs, and a snapshot invoked with a config it does not accept — so it is
written down rather than left to be rediscovered.

| first argument | tools |
|---|---|
| `gateway.ini` (a config file) | `sql_poll_logger.py` — **the only one** |
| the device path, with `--address` | everything else that talks to a machine: `meter_snapshot.py`, `meter_fingerprint.py`, `meter_crosscheck.py`, `accounting_summary.py`, `ticket_history.py`, `ticket_redeem.py`, `ticket_in_watch.py`, `handpay_clear.py`, `host_cashout.py`, `aft_cashout.py`, `aft_push_credits.py`, `aft_status.py`, `exception_monitor.py`, `connectivity_check.py`, `wager_categories.py`, `poll_test_tool.py`, and the probes |
| something else entirely | `capture_diff.py` takes two snapshot files, `soak_report.py` takes the database, `commission_gateway.py` takes flags only |

```bash
python3 examples/sql_poll_logger.py gateway.ini          # config
python3 examples/meter_snapshot.py /dev/ttyS0 --address 1  # port
```

Passing a `.ini` to a port-taking tool now says so, rather than reporting
pyserial's "could not open port gateway.ini: No such file or directory",
which names neither the mistake nor the fix.

Why the asymmetry exists at all: the poller is the one tool meant to run
unattended from a service unit, where connection details belong in a file
rather than a command line (MANUAL §4.6). The rest are things somebody runs
by hand at a cabinet, where typing the port is less friction than keeping a
file in step with it. That is a defensible split, not an accident — but it
is still a split, and it is the kind that only bites people who use both.

### 7.7 Pointing a tool at a cabinet that is in service

Every tool here talks to a cabinet over RS-485, and two of the constraints
on doing that have nothing to do with which tool it is.

**Never plug into a SAS port that a live host is already driving.** Two
masters on one line collide electrically. Both sides see CRC failures and
timeouts, and the casino's own system starts logging faults against a
machine that is fine. If the cabinet is wired to a CMS, **the cable has to
be swapped, not shared** — and that is an operations decision, not a
technical one.

**Work on idle cabinets, and this is the constraint most often missed.**
§2.2.1 requires a FIFO exception queue "of at least 20 elements in
non-volatile memory", and says that "in the event of exception queue
overrun, the oldest exception is lost". **While the CMS cable is unplugged,
nothing is draining that queue.** On an idle machine almost nothing is
generated and a ninety-second swap costs the CMS nothing. On a machine being
played, a single player generates around **2.4 exceptions a second** — so a
20-element queue fills in about **eight seconds**, and when the cable goes
back the host gets exception `0x70`, buffer overflow, plus a hole in its
accounting.

So: **nobody playing, cable swapped rather than shared, back within the
minute.** None of that is about this software being unsafe. It is what any
second host on a SAS line costs the first one.

**What `meter_snapshot.py` cannot do to a machine**, which is why it is the
tool to reach for when a cabinet cannot be taken out of service: it sends
**long polls only and never a general poll**, so it cannot consume a queued
exception even while it is connected. It sends no AFT transfer, no handpay
reset, no validation answer and no enable/disable. That is what makes it
safe to point at a cabinet with a player on it — the electrical caution
above still applies.

## 8. What the machines settled, and the tools that settled it

Everything in this section was read off hardware between 26 and 30 October
2026 — the lab EGT Premier (asset 246, SAS 6.02, 48 games) and a fourteen-
cabinet floor survey. Where a claim here disagrees with a planning document,
the measurement is the thing to trust and the document is the thing to
correct. The private repo carries the evidence trail in
`docs/project/HANDOVER.md` (private repository).

### 8.1 The meter mapping, proved three ways

```
[ticket_meter_identities.py is lab-only and is not in this repository -- see NimaSAS]
```

Read-only. Three independent checks, because a meter mapping is the one part
of an accounting system that cannot be caught by testing the system against
itself — a code tagged with the wrong name produces a number that is
internally consistent, reconciles against itself, and is wrong.

1. **The ten identities Table C-7 states in the meters' own descriptions.**
   Definitional, so a failure is the machine contradicting the specification.
2. **The same codes through LP `0x2F` and LP `0x6F`.** If both encodings
   agree, no choice of long poll can rescue a wrong code and the tagging is
   the only thing left that can be wrong.
3. **The all-source block against its SAS-only counterpart.** Reported
   AGREE/DIFFER rather than PASS/FAIL, because Table C-7's note makes a
   difference there a fact about the floor, not a fault in the meter.

Result on the lab cabinet: 10/10, 14/14, 8/8 twins, 4/4 aggregates, **zero
failures**.

Two things worth carrying into any CMS work:

- **`001A`–`001D` are play and win meters, not ticket meters.** `001C` is
  machine-paid paytable win; on a cabinet that had printed three tickets it
  read 16,222,006.
- **"Cashable tickets in" has three defensible definitions** differing by 40%
  on the lab machine: `000D` includes nonrestricted, `0029`/`0080` are regular
  cashable only, `0015` includes restricted too.

### 8.2 Coin in includes promotional play

Controlled test, not an identity: machine at zero credits, 20.00 nonrestricted
pushed, 10 games played. `0000` moved +500 and `001A` moved +500. The cabinet
held no cashable credit and SAS mandates restricted→nonrestricted→cashable
order, so every one of those 500 was promotional.

Lifetime on that cabinet, `0019` + `001A` were $29,193.51 of a $190,251.10
coin in — **15.3% house money**. "Cashable played" has no meter of its own;
compute it as `0000` − `0019` − `001A`.

Also worth knowing because it inverts: on this cabinet's own accounting
screen, **"Promotional" means SAS *nonrestricted* and "Non-cashable" means SAS
*restricted*.** Confirmed on six rows across three independent events. A CMS
mapped from screen labels rather than codes gets these backwards, and they are
the two that behave differently at cashout.

### 8.3 Real time events, and how slowly you can poll

```
python3 examples/polling_capability.py /dev/ttyS0 --address 1
python3 examples/rte_reconcile.py gateway.sqlite3
```

The first reads LP `0xA0` and reports Table 7.14e bit 0 — whether the machine
*declares* 40 ms capability — alongside the four spec passages that say what
that declaration does and does not mean. The second audits a soak database
four independent ways: `0x70` buffer overflow, game-start continuity through
§12.5.3's running `total_coin_in`, bill continuity through §12.5.1, and meter
reconciliation.

Two soaks, 11.5 h and 41.5 h, 16,536 game starts between them, at median
cycles of 9.75 s and ~12.6 s: **zero events lost, no buffer overflow during
either run.** The one `0x70` on record was drained from the machine's queue at
connect, left over from a power outage with no host attached — §2.2.1 reports
it "at the next opportunity", which is exactly where it appeared.

A caution the reconciler's own output states, and which it is worth reading
before concluding anything: **if the events exceed the meters, nothing was
lost** — events are being counted that the meter window never covered, which
is a windowing problem and not a protocol one. Run soaks with `--mode append`
so `meters_history` covers the whole run; the default ring keeps 200 rows and
will silently truncate a long one.

### 8.4 Handpays

```
python3 examples/handpay_queue_drain.py /dev/ttyS0 --address 1 --dry-run
```

§7.8.1 specifies an n-entry FIFO handpay queue, **minimum five**, and *"if the
handpay queue is already full, the oldest handpay record will be lost."* LP
`0x1B` returns the oldest **unreported** entry, marked reported only when the
response is acknowledged — and exception `0x52`, the only confirmation that a
handpay was resolved, is gated on that acknowledgement.

So a host that never drains the queue never learns a handpay was paid,
receives `0x51` every fifteen seconds forever, and eventually **destroys the
oldest records**. Measured on the lab cabinet: 250 × `0x51` in 64 minutes and
zero `0x52`, with handpays physically cleared inside that window, while the
queue head was a stale record masking two live lockups.

The tool records each entry durably **before** acknowledging it, because the
acknowledgement is what makes it unreadable again, and verifies the queue
actually advanced rather than assuming it did.

Confirmation that a handpay was paid comes from **Δ`0003`**, not from watching
the credit meter. During a lockup `000C` holds the full amount and `0003` is
still zero; `0003` moves at the attendant's reset. A counter waits for you, a
gauge transition does not.

### 8.5 Bills and currency

```
python3 examples/bill_in_watch.py /dev/ttyS0 --address 1
```

The cumulative bill meters are by **face value only** — Table C-7's `0059` is
"Total number of $1.00 bills to drop" and names no currency — so on a floor
accepting more than one, those counters cannot be separated afterwards. The
only per-note currency tag in SAS 6.02 is the country code in LP `0x48`, and
§7.11 keeps just the most recently accepted bill: *"It is up to the host to
request the bill information in a timely manner."* This tool reads it on the
bill-accepted exception rather than on a meter cadence, and says so out loud
when a second note arrives before the read.

**Do not use LP `0x1E` as a bill record.** It has fields for
$1/$5/$10/$20/$50/$100 only. Six test notes ($2, $5, $10, $20, $50, $100)
moved five of its counters; the $2 note had nowhere to land. Table C-7
`0040`–`0057` covers every denomination and recorded it correctly.

And one argument in RTE's favour, which is easy to miss after a day spent on
RTE causing trouble: §12.5.1's Bill Accepted event carries country code,
denomination code and count **inline**. On a mixed-currency floor that is the
only mode where per-note currency cannot be lost to a slow host.

### 8.6 When a long poll will not parse

```
[enabled_features_probe.py is lab-only and is not in this repository -- see NimaSAS]
```

A fixed-length read reports a count and throws the bytes away: `got 5/12 bytes
before timeout` says nothing about what the machine actually sent. This reads
until the line goes quiet instead, then finds where the frame really ends by
walking every prefix and testing its last two bytes as a CRC over the rest —
the one check a plausible misreading of the wrong bytes cannot pass.

It exists because of a specific trap. A CRC-valid frame with `FF` in the
second byte is a Table 12.5 real-time event, which means **RTE is enabled on
the machine**; varying answers across attempts look identical to a
desynchronised stream, and the two have opposite remedies. A stream that has
lost sync does not produce valid CRCs, so the positive evidence is tested
first.

The related symptom, worth recognising instantly: **a general poll returning a
byte equal to the machine's own address.** On address 1 that is `0x01`, and
Table A-1 defines no exception `0x01` at all. It means the Table 12.5 address
byte is being read as an exception code — RTE is on, and every tool that
assumes ordinary framing will mis-read everything. Recovery is
`exception_monitor.py --disable-rte`, or a machine power cycle.

**RTE state lives in the EGM, not the gateway**, and survives a gateway
reboot. §12's "default to the ordinary mode on initial power up" is the
machine's power.

### 8.7 Validation pool replacement

```
python3 examples/pool_replace.py gateway.sqlite3 --count 50 --max-age-hours 36
```

Works on a live database while the poller runs — no restart, no signal. The
poller selects `WHERE status = 'available'` at the moment it answers a `0x57`,
and both tools open the database through `open_gateway_db()`: WAL mode so a
reader is never blocked by the writer, and a 30-second busy timeout so a
replacement waits out the poller's 5–7 second cycle instead of failing.

Neither pragma was set before 2026-11-01, while this manual asserted the first
of them. A pool replacement attempted against a running soak failed with
`database is locked`. A database created before that change converts to WAL
the next time the poller starts.

**A top-up is not a replacement**, and the difference is mechanical: the
pool-age alert reads `MIN(issued_at)` over *available* rows, so adding fresh
numbers beside stale ones can never move it. Only retiring the old rows does.

Three rules it enforces, each a way this goes wrong quietly: `assigned` rows
are never touched because they are printed tickets; revoked rows stay in the
table because deleting them destroys the evidence the gateway ever held the
number; and revoke and re-issue are one transaction, because a revoke that
committed while the mint failed would leave the gateway unable to dispense and
turn the next cashout into a handpay.

---

### 8.8 Max bet does not come from LP `0x1F`, and this was got wrong for weeks

Table 7.10 makes LP `0x1F`'s max bet **one binary byte**: `01-FF`, "or FF if
largest configured max bet greater than or equal to 255". **255 is a
sentinel meaning "at least 255", never a reading.**

The lab EGT reports 255 while eleven of its forty-eight games are configured
above it and the true largest is **500**.

LP `0xB5` is 2 BCD (0000–9999), and at **game number 0** Table 7.23b has it
return "the largest max bet value" across every game the machine supports —
the machine-level answer, unsaturated, and reachable even on a machine that
answers LP `0x51` with zero games. `meter_snapshot.py` asks for game 0 first
and unconditionally for exactly that reason.

**Every zoom roulette station in the October survey reported 255; those
cabinets' real max bets are still unknown.**

### 8.9 The gateway's clock and the machine's are two different clocks

A gateway carried to a cabinet may have no network and a flat RTC battery,
so its own clock can be arbitrarily wrong — and then every file's
`taken_at_utc` is wrong together, while looking perfectly fine. The EGM
keeps its own time (LP `0x7E`), so recording both is what lets you work out
later which clock to distrust.

**They are in different time zones**, which is worth knowing before anyone
subtracts one from the other. `taken_at_utc` is UTC; the machine reports its
own **local** time. Measured on the lab cabinet: `taken_at_utc` 17:56:55
against `machine_time` 115655 — 11:56:55 CST, the same instant, six hours
apart on the page. **SAS does not report the cabinet's configured offset**,
so the conversion is something you have to know rather than something the
data carries.

## 9. Where to go next

- `COMMANDS.md` — every command that has actually run against a machine,
  with the ones that did not and why, in section 6. Kept current; it is
  the operational reference this manual explains.
- `docs/project/HANDOVER.md` — **private repo only.** The evidence trail
  behind §8, the open questions, and the floor-survey findings. Start
  there if you are picking this project up.
- `docs/project/MIGRATION-SPEC-AMENDMENTS.md` — **private repo only.** A
  section-by-section redline against the Linux migration technical
  specification, from the same evidence.
- `README.md` — repository layout and the licensing note on
  `docs/spec/` and `docs/sastest/` (private repo only — not present in
  the public code-only repo).
- `LINK-PROTOCOL.md` — **in this repository.** The gateway client
  (`python3 -m gateway.client`), ticket-in answered by a server, and the
  wire the two speak, complete enough to build a server from. The
  gateway's whole half of `gateway/` ships here. No server does: the
  project's own server program and its operating guide are kept private
  since 2026-12-01.
- `saspy/client.py`, and `tests/test_client.py` in the private repository — the authoritative,
  current list of implemented long polls.
- `saspy/crc.py` and `saspy/framing.py` — the module docstrings there
  document the CRC-16 wire-byte-order finding and general frame
  layout, for anyone extending the protocol coverage.

---

## 10. `poll_test_tool.py` — lab gateways only

> ⚠ **Do not run this before reading
> [POLL_TEST_TOOL_WARNING.md](POLL_TEST_TOOL_WARNING.md) and
> [POLL_TEST_TOOL_MANUAL.md](POLL_TEST_TOOL_MANUAL.md).** Both live
> beside this file in the repo root.

A bench instrument, not a gateway program. It serves a small local web
UI with two panels: one lists every long poll this client implements,
tagged in plain language ("Total value of bills in"), so you can fire
them at a machine by hand and see the raw reply; the other takes
free-form hex, so a code found in a forum post or a vendor doc can be
tried against real hardware. When an unknown code turns out to work, the
captured exchange is what lets it be added to `saspy` properly, with a
test behind it.

It is documented in its own two files rather than here because the
warnings are the larger part of it, and they should not be something you
scroll past on the way to something else. In short:

- **It sends whatever you tell it to.** Some SAS long polls move funds,
  pay out a ticket, or take a machine out of service. An unverified code
  may be any of those.
- **Recovering a stuck machine often ends in a RAM clear**, which
  permanently zeroes that machine's meters. Use machines whose meter
  history you are willing to lose, with no credits in them.
- **It must never be installed on a gateway serving live machines.** It
  belongs only on a gateway dedicated to laboratory use, and must be
  erased — and verified erased, `__pycache__` included — before a lab
  gateway is redeployed to a floor.

The two documents cover the consequences in full, the erase-before-
redeploy checklist, and how to actually drive the tool on Linux, Windows
or macOS.
