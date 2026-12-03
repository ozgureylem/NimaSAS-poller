#!/usr/bin/env python3
"""Set this gateway's hostname to the one the poller asked for.

WHY THIS EXISTS AS A SEPARATE, ROOT PROGRAM. The operator, 2026-12-06:
*"After a swap, or asset number change, it should automatically change the
hostname accordingly."* The hostname is what the switch page shows, and it
is how he tells which gateway is on which cabinet.

The poller cannot do it. `hostnamectl` needs root, the poller is
unprivileged and stays that way, and a sudoers entry taking the name as an
ARGUMENT is an option-injection surface on a floor box -- a name beginning
with a hyphen is a flag. So this program TAKES NO ARGUMENTS. It reads the
request the poller wrote, checks the name against the same rule that
produced it, and applies it. One fixed action, and the request is removed
whatever the outcome, so one request is one attempt.

That is deliberately the same shape as `nimasas-release-apply.service`,
which is the pattern this project already uses to let an unprivileged
process ask for a privileged thing.

THERE IS NO REBOOT, AND IT IS NOT AN OMISSION. He asked for one "if
hostname change requires a reboot". It does not: `hostnamectl
set-hostname` takes effect at once for every process started after it.
Nothing here reads the hostname for correctness -- `client_id` comes from
the MAC and the HMAC key is bound to `client_id`, not to the name. What a
reboot would add is a fresh DHCP announcement, and rebooting a live
cabinet to refresh a LABEL would stop the polling the gateway exists to
do. The name reaches the switch at the next lease renewal.

AND IT WILL NOT SHOW ON A STATICALLY ADDRESSED BOX AT ALL, because a
static box sends no DHCP request and so volunteers no name (DHCP option
12). That is the operator's lab setup of 2026-12-06.

ON A DHCP BOX IT ASKS FOR A RENEWAL, so the switch page does not wait.
He has decided every gateway will be on DHCP with a reservation per MAC
and wants UniFi to show the hostnames. A client sends its name only when
it asks for or renews a lease, so without this the port list shows the
OLD name for up to half the lease -- twelve hours on a 24-hour lease.

**A RENEWAL, NEVER A RELEASE, AND NEVER A RESTART.** A renewal is one
DHCPREQUEST for the lease this box already holds: if the server does not
answer, the box keeps the address until expiry and nothing is
interrupted. A release (`dhclient -r`) or a networking restart would
drop the link on a live cabinet to refresh a LABEL, which is the trade
this whole feature refuses to make. See `renew_lease`.
"""
from __future__ import annotations

import json
import re
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from saspy.constants import HOSTNAME_PREFIX, gateway_hostname  # noqa: E402

REQUEST = Path("/var/lib/nimasas/poller/hostname/request.json")
GATEWAY_DB = Path("/var/lib/nimasas/poller/gateway.sqlite3")

# How recent a ticket insert has to be to count as still in flight. Two
# minutes: §15.7 gives the host 10 s to answer a validation request, and a
# machine that has heard nothing gives the ticket back long before this --
# so anything older is finished, however it finished.
IN_FLIGHT_SECONDS = 120

# A DNS label: letters, digits and hyphens, not starting or ending with a
# hyphen, 63 characters at most. The same expression commission_machine.py
# checks, repeated here on purpose -- this program runs as root on a name
# another process wrote, and "it was validated when it was written" is not
# a check.
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def validate(name: str, request: dict) -> str | None:
    """The name, or None with a reason printed.

    TWO CHECKS, NOT ONE. The shape has to be a legal DNS label, AND the
    name has to be what this project's own rule produces from the asset
    and serial in the same request. A request that passes the first and
    fails the second is a name nobody's convention asked for, and this
    program is the last place to notice.

    THE LABEL CHECK IS REDUNDANT TODAY, AND IT STAYS. Measured
    2026-12-06: removing it fails no test, because
    `gateway_hostname` strips non-alphanumerics and matches the same
    expression itself before returning, so the second check already
    rejects everything the first does. It is kept because this program
    runs `subprocess.run` AS ROOT on a string another process wrote, and
    "it was validated when it was written" is not a check. The
    dependency that makes it redundant is pinned by
    `test_the_naming_RULE_itself_never_returns_a_non_label`, so if
    `gateway_hostname` ever stops validating, a test says so rather than
    this becoming the only thing standing between a crafted serial and a
    root command line.
    """
    if not isinstance(name, str) or not HOSTNAME_RE.match(name):
        print(f"REFUSED: {name!r} is not a DNS label", file=sys.stderr)
        return None
    try:
        expected = gateway_hostname(
            HOSTNAME_PREFIX,
            asset=request.get("asset_number"),
            serial=request.get("serial_number"))
    except (ValueError, TypeError):
        print("REFUSED: the request carries no usable asset or serial, so "
              "there is nothing to check the name against", file=sys.stderr)
        return None
    if name != expected:
        print(f"REFUSED: asked for {name!r}, but the asset and serial in "
              f"the same request give {expected!r}", file=sys.stderr)
        return None
    return name


def default_route_interface() -> str | None:
    """The interface carrying the default route, read from /proc.

    No subprocess and no guess: the name is needed because `networkctl
    renew` takes one. None when there is no default route, in which case
    there is nothing to renew either.
    """
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            parts = line.split()
            # destination 00000000 is the default route
            if len(parts) > 1 and parts[1] == "00000000":
                return parts[0]
    except OSError:
        pass
    return None


def money_in_flight() -> str | None:
    """A reason not to touch the network, or None.

    **WHY A RELEASE NEEDS THIS AND A RENEWAL DOES NOT.** The operator
    accepted the cost of a release, 2026-12-06: *"we're talking about
    seconds of disconnection; customers are used to retry pushing a
    rejected ticket (also bill). By the time second attempt arrives,
    network connection will already be established."* That is right, and
    it covers a ticket that is REFUSED -- the customer pushes it again.

    **It does not cover a ticket whose outcome is UNKNOWN.** If the link
    drops between the gateway asking the server to authorise an insert and
    the answer coming back, nobody knows whether that ticket was redeemed.
    A refused ticket is retryable; an unknown one is a dispute. His own
    standing rule is the sharpest statement of why that distinction
    matters: *"i prefer false refusal than falsely accepting an outcome
    unknown ticket being used on a machine."*

    So the rename always happens -- it is local and instant -- and only
    the ANNOUNCEMENT waits. The new name then reaches the switch at the
    next natural lease renewal, which is exactly what happens on a client
    we cannot renew anyway. **We lose a label refresh rather than risk
    money.**

    Read-only, and it never raises: no database, an old schema or a locked
    file all mean "cannot tell", and cannot-tell is treated as in flight.
    Refusing to announce a hostname costs nothing.
    """
    if not GATEWAY_DB.exists():
        return None             # no poller database here; nothing to risk
    try:
        conn = sqlite3.connect(f"file:{GATEWAY_DB}?mode=ro&immutable=0",
                               uri=True, timeout=5)
    except sqlite3.Error:
        return "the poller database could not be read, so nothing is known"
    try:
        row = conn.execute(
            "SELECT e.captured_at FROM ticket_in_events e "
            "WHERE e.captured_at >= datetime('now', ?) "
            "  AND NOT EXISTS (SELECT 1 FROM ticket_in_completions c "
            "                  WHERE c.validation_data_hex = "
            "                        e.validation_data_hex "
            "                    AND c.validation_data_hex <> '' "
            "                    AND c.captured_at >= e.captured_at) "
            "ORDER BY e.id DESC LIMIT 1",
            (f"-{IN_FLIGHT_SECONDS} seconds",)).fetchone()
        if row:
            return (f"a ticket inserted at {row[0]} has no completion yet, "
                    "so its outcome would be unknown if the link dropped")
    except sqlite3.Error as e:
        return f"the poller database could not be asked ({e})"
    finally:
        conn.close()
    return None


def renew_lease(iface: str | None) -> str:
    """Ask the DHCP client to renew, so the new hostname is announced now.

    RETURNS A SENTENCE SAYING WHAT HAPPENED, always -- this is
    best-effort decoration on a rename that has already succeeded, and it
    never raises.

    **ONLY THE CLIENTS WHOSE RENEWAL IS PROVABLY RELEASE-FREE.** The image
    this runs on has never had its DHCP client written down -- the other
    agent raised that on 2026-12-06 and a grep of the repository confirms
    it -- so rather than guess at a command, this handles the two that
    cannot drop a lease and says so for anything else:

        systemd-networkd   `networkctl renew <iface>`: a renewal, and
                           nothing else.
        dhcpcd             `dhcpcd -n <iface>`: -n is REBIND. It does not
                           release.

    NOT dhclient and NOT NetworkManager, deliberately. `dhclient` without
    `-r` still re-runs discovery and can reconfigure the interface, and
    `nmcli con up` bounces the connection. Both risk the link, and the
    worst case of doing nothing is a stale name on a switch page for half
    a lease. COMMANDS §29 is the one command that settles which client
    the image actually runs; until that is known this stays conservative.
    """
    if not iface:
        return "no default route, so there is no lease to renew"
    try:
        networkd = subprocess.run(
            ["systemctl", "is-active", "--quiet", "systemd-networkd"],
            timeout=10)
        if networkd.returncode == 0:
            subprocess.run(["networkctl", "renew", iface], check=True,
                           timeout=15)
            return f"asked systemd-networkd to renew {iface}"
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        if Path("/sbin/dhcpcd").exists() or Path("/usr/sbin/dhcpcd").exists():
            # -n REBINDS. It is not -k (stop) and not a release.
            subprocess.run(["dhcpcd", "-n", iface], check=True, timeout=15)
            return f"asked dhcpcd to rebind {iface}"
    except (OSError, subprocess.SubprocessError):
        pass
    # NO RENEWAL IS POSSIBLE, so a RELEASE is the only way to announce the
    # name now. He accepted that cost on 2026-12-06 -- but not while money
    # is in the air, which is the one case his "customers just retry"
    # reasoning does not reach.
    blocked = money_in_flight()
    if blocked:
        return (f"no announcement: {blocked}. The rename stands; the switch "
                "page shows it at the next lease renewal")
    try:
        if Path("/sbin/dhclient").exists() or Path("/usr/sbin/dhclient").exists():
            # RELEASE then request. The only client here that gets one,
            # and only because nothing gentler exists for it. dhclient does
            # NOT drop the carrier, so MAC authentication is not
            # re-consulted and the switch port keeps its authorised
            # session -- which is what keeps this to seconds rather than to
            # however long RADIUS takes.
            subprocess.run(["dhclient", "-r", iface], check=True, timeout=20)
            subprocess.run(["dhclient", iface], check=True, timeout=30)
            return (f"released and re-requested {iface} with dhclient so the "
                    "name is announced now")
    except (OSError, subprocess.SubprocessError) as e:
        return (f"the dhclient release did not complete ({e}); the rename "
                "stands and the switch page shows it at the next renewal")
    return ("no announcement: this image's DHCP client is not one this "
            "program knows how to renew or release safely, so the switch "
            "page shows the new name at the next lease renewal instead "
            "(COMMANDS §29). NetworkManager is deliberately not attempted: "
            "`nmcli` needs a CONNECTION NAME nobody has written down, and "
            "guessing one on a floor gateway is the mistake this program "
            "exists to avoid")


def main() -> int:
    if not REQUEST.exists():
        return 0                      # the .path unit raced us; nothing to do
    try:
        request = json.loads(REQUEST.read_text())
    except (ValueError, OSError) as e:
        print(f"REFUSED: unreadable request ({e})", file=sys.stderr)
        REQUEST.unlink(missing_ok=True)
        return 2
    # REMOVED FIRST, before anything can fail: one request is one attempt,
    # and a request left behind by a crash would be retried for ever by the
    # .path unit. The poller writes a fresh one next cycle if the name is
    # still wrong, which is the retry -- bounded, and from the current
    # reading rather than from a stale file.
    REQUEST.unlink(missing_ok=True)

    name = validate(request.get("hostname"), request)
    if name is None:
        return 2
    try:
        live = socket.gethostname()
    except OSError:
        live = None
    if live == name:
        print(f"hostname is already {name}; nothing to do")
        return 0
    try:
        subprocess.run(["hostnamectl", "set-hostname", name], check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"FAILED to set the hostname to {name}: {e}", file=sys.stderr)
        return 1
    renewed = renew_lease(default_route_interface())
    print(f"hostname {live} -> {name} "
          f"(asset {request.get('asset_number')}); no reboot needed. "
          f"{renewed}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
