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
12). That is the operator's lab setup of 2026-12-06. For the switch view
itself the answer is the server pushing a UniFi alias per MAC, which is
`gateway/` work and not this program's job.
"""
from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from saspy.constants import HOSTNAME_PREFIX, gateway_hostname  # noqa: E402

REQUEST = Path("/var/lib/nimasas/poller/hostname/request.json")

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
    print(f"hostname {live} -> {name} "
          f"(asset {request.get('asset_number')}); no reboot needed. "
          "The switch page shows it at the next DHCP lease renewal, and "
          "not at all while this box is statically addressed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
