# Installing the poller, headless

This is the whole install, on a machine with no desktop and no browser.
It is short because the poller has one dependency.

Everything in section 1 and section 2 was run end to end on
Ubuntu 24.04 / Python 3.11 before this file was written. The Windows and
macOS sections are the same four steps with that platform's spellings;
where a step could not be exercised here it says so, rather than
implying it was.

---

## 0. What the poller actually needs

| | |
|---|---|
| Python | **3.10 or newer** (`requires-python = ">=3.10"` in `pyproject.toml`) |
| One Python package | **`pyserial` 3.5 or newer** |
| For the test suite only | `pytest` 7 or newer |
| Serial line | **19200 baud, 8 data bits, 1 stop bit, SPACE parity** |
| Adapter | one whose UART can set **mark/space parity** |

Two of those deserve more than a table row.

**There is nothing to build and nothing to `pip install` from this
repository.** Every tool puts the repository root on `sys.path` itself,
so a tool runs from any working directory as soon as `pyserial` is
importable. `pip install -e .` works and is harmless, but it is not a
step. This was checked the blunt way: all 29 tools answered `--help`
from `/`, in a virtual environment containing `pyserial` and nothing
else.

**AND THE HARNESS PINOUT IS THE PART THAT COST A DAY.** Measured on an
EGT cabinet, 2026-11-30/12-01. A DB9 harness wired **2-3-5** -- which is
RXD, TXD, GND on a standard PC DB9, i.e. the obvious wiring -- polled
general polls perfectly and failed every multi-byte long poll. One wired
**4-3-5** polls cleanly.

So this port does **not** use the standard PC assignment: the line the
cabinet drives arrives on **pin 4**, not pin 2. Pin 5 is signal ground in
both. Pin 1 (DCD, or a shield) is not needed -- SAS needs TX, RX and
signal ground and nothing else -- so a 4-3-5-1 bill-validator cable works
with pin 1 left unconnected.

    use      4 - 3 - 5
    NOT      2 - 3 - 5

**Why the wrong pinout is so expensive to diagnose.** With RX on a pin
the cabinet does not drive, the gateway transmits correctly and listens
to nothing, so what comes back is its own frame picked up as crosstalk
from the adjacent transmit pin -- bytes that look like a reply, carry the
CRC this host just computed, and arrive in roughly the number just sent.
`SASLoopbackError` now names that condition in one line
(`saspy/transport.py`); before it existed the same evidence read as a
cable fault, an adapter fault, a cabinet fault and an earthing fault in
turn.

**Confirm a harness with the sweep, with no monitor attached:**

    python3 examples/wire_diagnostics.py /dev/ttyS0 --address 1

Section C must read 10/10. Sections A and B passing prove nothing on
their own -- a general poll is one byte and survives a link that cannot
carry a frame.

**The adapter is the part people get wrong.** SAS marks the first byte
of every message with a 9th bit, which this code produces as mark/space
parity (`saspy/serial_port.py`). Plenty of cheap USB-RS232 bridges
cannot do mark/space parity at all — the lab's udev rule binds an FTDI
device (`idVendor 0403`) for exactly this reason. Buy FTDI-class
hardware, or expect to debug a wiring problem you do not have.

An adapter that *refuses* space parity is caught at open, with a message
that names the adapter as the cause. An adapter that *accepts* the
setting and then quietly ignores it cannot be detected from this side of
the wire — `saspy/serial_port.py` says so in its own docstring. So a
port that opens cleanly means "the driver did not refuse", **not** "the
9th bit is reaching the machine". If every poll still times out, the
adapter is not yet cleared.

---

## 1. Linux (Debian, Raspberry Pi OS, Ubuntu)

### 1.1 System packages

```bash
sudo apt update
sudo apt install -y git python3 python3-serial
```

`python3-serial` is the distribution's `pyserial`. Installing it with
apt rather than pip is deliberate on a gateway: it puts the module where
the **system** `python3` can see it, which is what
`deploy/nimasas-poller.service` runs, and it survives a distribution
upgrade without anyone remembering a virtual environment exists.

> **Do not reach for `pip install pyserial` on a fresh Raspberry Pi OS
> or Ubuntu.** Both ship PEP 668 marker files, and pip will refuse with
> `error: externally-managed-environment`. That refusal is correct and
> should not be argued with using `--break-system-packages`. Use the apt
> package above for a gateway, or a virtual environment (§1.2) for a
> workstation.

### 1.2 Only on a workstation: a virtual environment

Skip this on a gateway. On a development machine, where you want the
test suite and do not want to touch system Python:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install pyserial pytest
```

On Debian/Ubuntu `python3 -m venv` needs `sudo apt install -y python3-venv`
first; Raspberry Pi OS already has it.

### 1.3 The repository

```bash
sudo mkdir -p /opt/nimasas
sudo chown "$USER" /opt/nimasas
git clone https://github.com/ozgureylem/NimaSAS-poller.git /opt/nimasas
cd /opt/nimasas
```

`/opt/nimasas` is the path `MANUAL.md` §4.6 assumes for a floor install.
Anywhere else works — but **there are twenty path and user lines across
the three units, not three.** This section said "the three lines to
change" until 2026-11-29, and so did the poller unit's own header.

Do not count them from a document. Find them:

```bash
grep -n "/home/nimasas\|User=nimasas" deploy/*.service
```

| unit | lines to change |
|---|---|
| `nimasas-poller.service` | 9 — `Documentation`, `User`, `WorkingDirectory`, three `ExecStart` lines, `ExecStartPre`, `ReadWritePaths`, plus `ProtectHome` |
| `nimasas-gateway-client.service` | 5 |
| `nimasas-db-maintain.service` | 6 |

**Or do not edit them at all.** `deploy/install_gateway.py` makes those
twenty edits itself, for a layout that keeps code, data and
configuration apart — which is the layout of the master image gateways
are cloned from:

| | |
|---|---|
| code | `/opt/nimasas/releases/<version>/`, with `/opt/nimasas/current` pointing at the active one |
| database and `gateway.ini` | `/var/lib/nimasas/poller/` |
| account | the owner of that directory, or whoever ran `sudo` |

Clone anywhere, then install from the clone:

```bash
git clone --depth 1 https://github.com/ozgureylem/NimaSAS-poller.git ~/nimasas-src
sudo python3 ~/nimasas-src/deploy/install_gateway.py install
python3 /opt/nimasas/current/deploy/install_gateway.py status
```

It copies the clone into a new release folder, switches `current` to it,
and writes the poller, gateway-client and maintenance units with their
paths and account already rewritten. It stops, changing nothing, if a
unit line still names a home directory after rewriting. **It enables and
starts nothing**: it prints the commissioning lines to run next, and a
machine with no `gateway.ini` should not be polling. The previous
release stays on disk.

Before taking an image of a machine for cloning, strip what must differ
between two gateways. Without `--yes` this only lists what it would
remove:

```bash
sudo python3 /opt/nimasas/current/deploy/install_gateway.py seal
sudo python3 /opt/nimasas/current/deploy/install_gateway.py seal --yes
sudo poweroff
```

That removes the database, `gateway.ini`, the SSH host keys, the
first-boot marker and shell history, empties `/etc/machine-id` and
disables the three units. Take the image **before the machine boots
again**: the first boot makes new host keys and a new machine id, and an
image taken afterwards hands the same ones to every clone. Two gateways
with one database are one gateway to the server.

**`ExecStartPre` is why an undercount is not a tidiness problem.** It
begins with `-`, which tells systemd to **ignore its failure**. A wrong
path there means the real time event pre-clear silently never runs, and
the first symptom is a cabinet stuck in Table 12.5 framing with nothing
in the log explaining it.

**And the user name is a trap of its own.** These units ship with
`User=nimasas`. If the account on your gateway is spelled differently —
`nima-sas`, say — every path above is wrong as well as the user, and
`ReadWritePaths` failing means the poller starts and cannot write its
database.

### 1.4 Permission to open the serial port

On Debian the serial device belongs to group `dialout`. Without
membership the open fails with `EACCES`, which reads like a missing port
rather than a missing group:

```bash
sudo usermod -aG dialout "$USER"
```

**Log out and back in** — group membership is picked up at login, not by
the running shell. `id -nG` should then list `dialout`.

### 1.5 Which device is it

```bash
ls -l /dev/serial/by-id/      # USB adapters, by their own identity
ls -l /dev/ttyUSB* /dev/ttyS* 2>/dev/null
```

A USB adapter is normally `/dev/ttyUSB0`; an on-board UART is
`/dev/ttyS0`. Prefer the stable name under `/dev/serial/by-id/`, or bind
your own with a udev rule — `MANUAL.md` §4.6 has the rule and the
reason, which is that a re-enumeration can otherwise point a gateway at
a different cabinet without saying so.

On a Raspberry Pi using the **on-board** UART rather than a USB adapter,
the serial console owns that port until you take it away
(`sudo raspi-config` → Interface Options → Serial Port → login shell
**no**, hardware **yes**). A USB adapter needs none of this, which is
one more reason the lab uses one.

---

## 2. Proving the install, with no EGM attached

Do this before going near a machine. It needs no serial port at all.

```bash
cd /opt/nimasas
for f in examples/*.py deploy/*.py; do
    python3 "$f" --help >/dev/null || echo "BROKEN: $f"
done
echo "sweep done"
```

Silence followed by `sweep done` means every tool in the tree parses,
imports and can describe itself. Any line starting `BROKEN:` names a
tool whose dependencies are not satisfied — in practice, `pyserial`
missing.

With `pytest` available, the real check:

```bash
python3 -m pytest -q
```

Look for **zero failures**. A number of tests skip, and that is
expected: this repository is a mirror of a lab tree, and the tests that
exercise lab-only apparatus skip when the apparatus is absent rather
than quietly passing. Skips are fine. Failures are not.

> This is as far as you can get without hardware, and it is further than
> it sounds — it proves Python version, `pyserial`, the protocol codec
> and the SQL layer. What it cannot prove is parity on the wire. A
> virtual tty accepts mark/space parity and ignores it, so a loopback
> test of the wakeup bit would report success it has not earned.

---

## 3. Proving the install against a real machine

In this order. Each step is cheap and tells you something the next one
assumes.

```bash
python3 examples/connectivity_check.py /dev/ttyUSB0 --address 1
```

"Address is live" means wiring, baud, parity and address are all right.
If it fails, the tool's own troubleshooting output is the next thing to
read — at this stage nearly every problem is wiring, address or
adapter, not code.

Do not know the address:

```bash
python3 examples/address_scan.py /dev/ttyUSB0 --range 1-8
```

Then, before trusting a poll loop on this cabinet:

```bash
python3 examples/wire_diagnostics.py /dev/ttyUSB0 --address 1
python3 examples/polling_capability.py /dev/ttyUSB0 --address 1
```

All four of these only read. None changes a meter, moves money, or
alters machine state.

---

## 4. From working install to running gateway

```bash
python3 examples/commission_gateway.py --output gateway.ini
python3 examples/sql_poll_logger.py gateway.ini --db gateway.sqlite3
```

`commission_gateway.py` finds the port and address and writes the config
file; `sql_poll_logger.py` is the gateway proper.

**`sql_poll_logger.py` is the one tool that takes a config file rather
than a device path.** Every other tool that talks to a machine takes
`/dev/...`. Both directions of that confusion have cost real bench time,
so the test suite now enforces it across every document in this
repository (`tests/test_commands_doc.py`, private repository).

To survive a reboot, install the unit:

```bash
sudo cp deploy/nimasas-poller.service /etc/systemd/system/
sudoedit /etc/systemd/system/nimasas-poller.service   # paths, port, address
sudo systemctl daemon-reload
sudo systemctl enable --now nimasas-poller
journalctl -fu nimasas-poller
```

**Read the unit before enabling it.** It ships with the lab gateway's
own paths, user and serial port. Editing it is a step, not an optional
tidy-up — see §1.3 for the full list and for why `ExecStartPre` makes a
missed line silent rather than loud.

Then prove no stale path survived, before `enable --now`:

```bash
grep -n "/home/nimasas\|User=nimasas" /etc/systemd/system/nimasas-*.service
```

Anything that command prints is a line you have not edited yet. It
should print nothing.

### What goes in `gateway.ini`

`commission_gateway.py` writes it, which is the way to produce one. This
is what it contains, so a hand-written or inherited file can be checked
against it:

```ini
[connection]
port = /dev/ttyS0
address = 1
baudrate = 19200
reconnect = true

[machine]
asset_number = 246

[server]
host = 10.0.0.5
port = 7000
```

`[connection] port` and `address` are the only required values; the
poller refuses to start without them, by name. `reconnect` belongs in
`[connection]` and nowhere else — put it under `[machine]` and the
poller honours it once and tells you to move it. `[server]` is only read
when the gateway talks to a server; see `LINK-PROTOCOL.md`.

`COMMANDS.md` is the per-task command list from here on.

---

## 5. Windows

Same four steps. The spellings differ and no step below was executed on
Windows while writing this file.

```
winget install Python.Python.3.12
winget install Git.Git
```

```
git clone https://github.com/ozgureylem/NimaSAS-poller.git C:\nimasas
cd C:\nimasas
py -3 -m venv .venv
.venv\Scripts\activate
pip install pyserial pytest
```

Windows has no PEP 668 marker, so `pip install pyserial` into a virtual
environment is the ordinary path here.

Find the port in Device Manager under **Ports (COM & LPT)**, or:

```
python -c "import serial.tools.list_ports as p; [print(x.device, x.description) for x in p.comports()]"
```

Ports are `COM1`, `COM3`, … and go where `/dev/ttyUSB0` goes:

```
python examples\connectivity_check.py COM3 --address 1
python -m pytest -q
```

FTDI adapters need FTDI's VCP driver if Windows does not supply one.
A COM number above 9 is written `COM12` in these commands and
`\\.\COM12` only if some other program insists on it; `pyserial` handles
the plain form.

---

## 6. macOS

```
brew install python@3.12 git
git clone https://github.com/ozgureylem/NimaSAS-poller.git ~/nimasas
cd ~/nimasas
python3 -m venv .venv
. .venv/bin/activate
pip install pyserial pytest
```

Homebrew Python has no PEP 668 marker; a virtual environment is still
the right habit.

Finding the port, and the one macOS trap:

```
ls /dev/cu.*
```

**Use the `/dev/cu.*` name, not `/dev/tty.*`.** They are the same
hardware. Opening the `tty.` name makes the process wait for carrier
detect, which an EGM does not assert, so the tool hangs with no error —
it looks exactly like a dead cable. The `cu.` name does not wait.

```
python3 examples/connectivity_check.py /dev/cu.usbserial-10 --address 1
python3 -m pytest -q
```

No `dialout` equivalent is needed; macOS grants the console user access
to USB serial devices.

---

## 7. When it does not work

| Symptom | Cause | Fix |
|---|---|---|
| `error: externally-managed-environment` | PEP 668: system Python is distribution-managed | `sudo apt install python3-serial`, or a virtual environment (§1.2) |
| `ModuleNotFoundError: No module named 'serial'` | `pyserial` missing, or installed for a different interpreter | Install it for the interpreter you are actually running; `python3 -c "import serial; print(serial.__version__)"` |
| `Permission denied` / `EACCES` on the port | not in `dialout` | §1.4, **then log out and back in** |
| `cannot set mark/space parity` | the adapter's UART cannot do the 9th bit | Use an FTDI-class adapter. Not the wiring, baud or address |
| Port opens, every poll times out | wiring, address, or an adapter that accepts space parity and ignores it | `address_scan.py`; then suspect the adapter again (§0) |
| Tool hangs with no output, macOS | opened `/dev/tty.*` instead of `/dev/cu.*` | §6 |
| Phantom `exception 0x01` on every poll | a previous run was killed with RTE still enabled in the cabinet | `python3 examples/exception_monitor.py /dev/ttyUSB0 --address 1 --disable-rte` |
| Device name moved between reboots | USB re-enumeration | `/dev/serial/by-id/`, or a udev `SYMLINK` — `MANUAL.md` §4.6 |
| `/dev/ttyS0` busy on a Raspberry Pi | the serial console holds it | `raspi-config`, §1.5 — or use a USB adapter |

---

## 8. Swapping a gateway on a cabinet that was already being polled

Replacing the box, not the machine. Everything below is about what the
NEW gateway does and does not know.

### Stop the old one first. Not "mostly stopped"

```bash
sudo systemctl stop nimasas-poller.service
```

```bash
systemctl is-active nimasas-poller.service
```

**Two gateways on one SAS bus is the one failure this software cannot
detect.** `/dev/ttyS0` is exclusive per machine, so it protects you from
two processes on ONE gateway — it does nothing about two gateways wired
to the same cabinet. Both will poll, the machine answers whichever asked,
and each sees a stream with holes it will attribute to the cabinet.
Confirm the old unit is stopped, or unwired, before the new one starts.

Stop it with SIGTERM — `systemctl stop`, or `pkill -TERM` — never
`kill -9`. SIGTERM runs the teardown that disables RTE. SIGKILL cannot be
caught and leaves the cabinet in a mode every other tool mis-reads.

### The new gateway does not know the cabinet, and should not pretend to

| What | Lives where | Survives a gateway swap? |
|---|---|---|
| meter history, events, tickets | the gateway's SQLite file | **no** — the new file is empty |
| the machine epoch | the gateway's SQLite file | **no** — a fresh database opens a `first_seen` epoch |
| the Table C-7 verdict | the gateway's SQLite file (`c7_verdicts`) | **no** |
| serial, asset, SAS version | the cabinet | yes — read by the interrogation |

So on first start the new gateway interrogates, finds no stored verdict,
and **cross-checks Table C-7 from scratch.** With
`--disable-gaming-until-c7-verdict` set that is a lockout of roughly
45–90 seconds rather than the 1–2 seconds an already-verified cabinet
takes. **That is correct, not a regression** — the verdict is this
gateway's measurement of this cabinet, and a box that has never measured
it does not inherit the answer.

`epoch 1 opened (first_seen)` on first start is also correct, and is not
a machine-change alarm. There was nothing to compare against yet.

### The flags do not travel either

Nothing in this repository ships an INI. Copy the old gateway's
`gateway.ini` across, or write the flags out again — in particular
`--disable-gaming-until-c7-verdict`, which is **off by default**, so a
new gateway runs with no play lockout at all unless you ask for one.

### Ticket-in will refuse everything until the new gateway is commissioned

With `--server-ticket-authority`, every ticket is asked of the server and
refused with `0x80` if nothing answers. A new gateway has no client id,
no HMAC key and no server public key, so until it is commissioned **every
ticket-in is handed back** — which is the designed behaviour, not a
fault: a server outage must halt ticket-in. See `LINK-PROTOCOL.md`.

### What to watch on the first start

```bash
journalctl -u nimasas-poller.service --since "10 minutes ago" -o cat --no-pager | grep -E "epoch|interrogation [0-9]+ \(|LOCKED OUT|GIVEN BACK|VERIFIED|ANSWERING|PROVISIONAL|EVENTS LOST"
```

Expected on a cabinet with history: `epoch 1 opened (first_seen)`, then
`Table C-7 is ANSWERING`, then `VERIFIED against ... single-meter
pair(s) and ... validation meter(s)`, then `Play GIVEN BACK`.

A cabinet that was RAM-cleared before the swap reads zero on every
comparable meter, so it gets `Table C-7 PROVISIONALLY accepted` instead —
C-7 in use, nothing written down, every pair still owed. The ordinary
bill-in / ticket-out / ticket-in test is what settles it: see
`COMMANDS.md`, "Watching a newly RAM-cleared cabinet reach its verdict".

---

## Where to go next

- **`COMMANDS.md`** — the command for each task, grouped by what it does
- **`MANUAL.md`** — one section per tool, with flags and troubleshooting
- **`README.md`** — what this repository is, and what is deliberately not in it
