#!/usr/bin/env python3
"""Install this checkout as a gateway release, and seal a master image.

    sudo python3 deploy/install_gateway.py install     put this checkout in place
         python3 deploy/install_gateway.py status      what is installed, read-only
    sudo python3 deploy/install_gateway.py seal --yes   strip identity before imaging

WHY THIS EXISTS. The master image was found on 2026-11-29 with an updater
and a first-boot unit on it, a placeholder release dated 10 November, and
no poller unit, no gateway client unit and no maintenance timer. The unit
files in this directory name the lab's account and a home directory; the
image keeps code, data and configuration apart. Somebody would have had to
edit three units by hand on a machine that is then copied onto a floor.

THE LAYOUT, which is the one `nimasas-update` on the image already uses:

    /opt/nimasas/releases/<version>/   one folder per release, code only
    /opt/nimasas/current               symlink to the active release
    /var/lib/nimasas/poller/           gateway.sqlite3 and gateway.ini
    /var/lib/nimasas/previous-version  what `nimasas-update rollback` reads

`install` writes the same `previous-version` the updater does, so a
release put in place by hand can be rolled back by the updater's own
command, and nothing here has to be undone when signed releases exist.

WHAT `install` DOES NOT DO: enable or start anything. A master image has
no gateway.ini and no link key, and a unit enabled there would start on
every clone before anyone had commissioned it. Commissioning enables.

WHAT `seal` IS FOR. Two gateways cloned with the same database look like
one gateway to the server (row identity is the database's instance id),
and two with the same SSH host keys cannot be told apart by an operator's
known_hosts. `seal` removes what must differ per gateway. It is
destructive and says what it will do before it does it.

Imports nothing from `gateway` or `examples`: it must run from a checkout
that has never been installed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
UNITS = ("nimasas-poller.service", "nimasas-gateway-client.service",
         "nimasas-db-maintain.service", "nimasas-db-maintain.timer",
         "nimasas-release-apply.service", "nimasas-release-apply.path",
         "nimasas-hostname.service", "nimasas-hostname.path")
# Enabled by `install` itself, on a master image too. It is not a service
# that polls or connects: it watches for one file, which only a
# commissioned client told by its server ever writes. Without it the
# server cannot update this gateway (gateway/update.py).
#
# The hostname watcher is the same kind of thing (2026-12-06): it watches
# for one file, which the poller writes when the cabinet's asset number
# gives this gateway a different name (RamSys + the asset padded to six).
# A root-owned step with no arguments then sets it. Without the watcher
# the poller's request is written and nothing ever reads it.
ALWAYS_ON = ("nimasas-release-apply.path", "nimasas-hostname.path")
# What commissioning enables, in the order it should.
ENABLE = ("nimasas-poller.service", "nimasas-gateway-client.service",
          "nimasas-db-maintain.timer")
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]+$")     # nimasas-update's own rule
# The lab's account, with the hyphen the private tree uses and without the
# one the public mirror publishes. Both must be recognised: this file is
# the same in both repositories.
HOME = r"/home/nima-?sas"
SKIP = shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "*.sqlite3",
                              "*.sqlite3-wal", "*.sqlite3-shm", "gateway.ini",
                              ".pytest_cache")


class Layout:
    def __init__(self, root="/", user="nima"):
        root = Path(root)
        self.root = root
        self.user = user
        self.opt = root / "opt/nimasas"
        self.releases = self.opt / "releases"
        self.current = self.opt / "current"
        self.state = root / "var/lib/nimasas"
        self.data = self.state / "poller"
        self.systemd = root / "etc/systemd/system"
        self.ssh = root / "etc/ssh"
        self.machine_id = root / "etc/machine-id"

    # The paths as a UNIT must name them: always absolute on the real
    # machine, whatever `root` a test installed into.
    code_path = "/opt/nimasas/current"
    data_path = "/var/lib/nimasas/poller"


def render_unit(text: str, user: str) -> str:
    """One shipped unit, rewritten for the image's layout.

    Order matters: the two files that move OUT of the code directory are
    rewritten before the code directory itself, or the database would
    follow the code into a release folder and be lost at the next update.

    Anything left naming the lab's home directory afterwards is a line
    this function does not understand, and the install stops. A unit
    quietly pointing at a path that does not exist is a gateway that
    never starts, discovered on a floor.
    """
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            out.append(line)
            continue
        if re.match(r"^User=", line):
            line = f"User={user}"
        line = re.sub(HOME + r"/NimaSAS/gateway\.sqlite3",
                      f"{Layout.data_path}/gateway.sqlite3", line)
        line = re.sub(HOME + r"/gateway\.ini",
                      f"{Layout.data_path}/gateway.ini", line)
        if re.match(r"^ReadWritePaths=" + HOME + r"/NimaSAS\s*$", line):
            line = f"ReadWritePaths={Layout.data_path}"
        line = re.sub(HOME + r"/NimaSAS", Layout.code_path, line)
        if re.search(r"/home/nima", line):
            raise ValueError("a unit line still names the lab's home "
                             f"directory after rewriting: {line.strip()!r}")
        out.append(line)
    return "\n".join(out) + "\n"


def default_version(repo: Path, today: dt.date | None = None) -> str:
    """Date plus the commit, so two installs on one day are two releases
    and the folder name says which code it holds."""
    day = (today or dt.date.today()).strftime("%Y.%m.%d")
    try:
        sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        sha = ""
    return f"{day}-{sha}" if sha else day


def current_version(layout: Layout) -> str | None:
    if layout.current.is_symlink():
        return Path(os.readlink(layout.current)).name
    return None


def switch(layout: Layout, version: str) -> None:
    """Atomic, as nimasas-update does it: a poller starting mid-switch
    sees the old release or the new one, never neither."""
    new = layout.opt / "current.new"
    if new.is_symlink() or new.exists():
        new.unlink()
    new.symlink_to(layout.releases / version)
    os.replace(new, layout.current)


def _activate(layout: Layout, version: str, rendered: dict, reload: bool) -> None:
    previous = current_version(layout)
    if previous and previous != version:
        layout.state.mkdir(parents=True, exist_ok=True)
        (layout.state / "previous-version").write_text(previous + "\n")
    switch(layout, version)
    layout.systemd.mkdir(parents=True, exist_ok=True)
    for unit, text in rendered.items():
        (layout.systemd / unit).write_text(text)
    if reload:
        subprocess.run(["systemctl", "daemon-reload"], check=False)
        subprocess.run(["systemctl", "enable", "--now", *ALWAYS_ON], check=False)


def activate(layout: Layout, version: str, *, reload=True, say=print) -> int:
    """Make a release that is ALREADY on disk the current one: its unit
    files, then the link. This is what going back to an earlier release
    is, and what gateway/update.py calls when the server names a release
    this gateway still holds."""
    tree = layout.releases / version
    try:
        rendered = {u: render_unit((tree / "deploy" / u).read_text(), layout.user)
                    for u in UNITS}
    except (OSError, ValueError) as e:
        say(f"REFUSED: release {version} cannot be activated: {e}")
        return 2
    _activate(layout, version, rendered, reload)
    say(f"release {version} is now current")
    return 0


def install(layout: Layout, repo: Path, version: str, *, chown=True,
            reload=True, say=print) -> int:
    """CALLED BY OLDER RELEASES. gateway/update.py runs the NEW release's
    installer from the OLD release's process, so `Layout(root, user)` and
    this signature are a contract between releases: add keyword arguments
    with defaults, never change or remove these."""
    if not VERSION_RE.match(version):
        say(f"version {version!r} must be letters, digits, dot, dash or "
            "underscore (the updater's rule).")
        return 2
    for unit in UNITS:
        if not (repo / "deploy" / unit).is_file():
            say(f"{repo}/deploy/{unit} is missing: this is not a complete "
                "checkout of the gateway.")
            return 2
    # Rendered BEFORE anything is written, so a unit the installer cannot
    # rewrite stops the install with the old release still current.
    try:
        rendered = {u: render_unit((repo / "deploy" / u).read_text(), layout.user)
                    for u in UNITS}
    except ValueError as e:
        say(f"REFUSED: {e}")
        return 2

    target = layout.releases / version
    if target.exists():
        say(f"{target} already exists. A release folder is never rewritten "
            "in place; give --version another name.")
        return 2
    layout.releases.mkdir(parents=True, exist_ok=True)
    staging = layout.releases / f".install.{version}"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(repo, staging, ignore=SKIP, symlinks=True)
    (staging / "VERSION").write_text(version + "\n")
    os.replace(staging, target)

    layout.data.mkdir(parents=True, exist_ok=True)
    if chown:
        account = pwd.getpwnam(layout.user)
        os.chown(layout.data, account.pw_uid, account.pw_gid)

    previous = current_version(layout)
    _activate(layout, version, rendered, reload)

    say(f"installed release {version} (previous: {previous or 'none'})")
    say(f"  code    {Layout.code_path} -> {target}")
    say(f"  data    {Layout.data_path}  (owner {layout.user})")
    say(f"  units   {', '.join(u for u in UNITS if u not in ALWAYS_ON)}  "
        "-- written, NOT enabled")
    say(f"          {', '.join(ALWAYS_ON)}  -- enabled: it only watches for "
        "an update the server asks for")
    say("")
    say("Nothing was started. On a MASTER IMAGE stop here, then `seal`.")
    say("On a gateway being commissioned, as the gateway's user:")
    say(f"  cd {Layout.code_path}")
    say(f"  python3 examples/commission_gateway.py --output {Layout.data_path}/gateway.ini")
    say("then the server-link `commission` line the server printed, with")
    say(f"  --db {Layout.data_path}/gateway.sqlite3")
    say("and only then:")
    say(f"  sudo systemctl enable --now {' '.join(ENABLE)}")
    say("To go back to the release before this one:")
    say("  sudo nimasas-update rollback")
    return 0


def status(layout: Layout, say=print) -> int:
    say(f"release   : {current_version(layout) or 'NONE (no current link)'}")
    releases = sorted(p.name for p in layout.releases.glob("*")
                      if p.is_dir() and not p.name.startswith("."))
    say(f"on disk   : {' '.join(releases) or '(none)'}")
    for name in ("gateway.ini", "gateway.sqlite3"):
        present = (layout.data / name).exists()
        say(f"{name:<16}: {'present' if present else 'absent (not commissioned)'}")
    for unit in UNITS:
        installed = (layout.systemd / unit).exists()
        say(f"{unit:<33}: {'installed' if installed else 'NOT INSTALLED'}")
    keys = sorted(p.name for p in layout.ssh.glob("ssh_host_*_key"))
    say(f"host keys : {len(keys)} ({'this machine has an identity' if keys else 'none: sealed'})")
    marker = layout.state / "firstboot.done"
    say(f"firstboot : {'has run on this machine' if marker.exists() else 'will run at next boot'}")
    return 0


def seal_plan(layout: Layout, remove_authorized_keys: bool) -> list[tuple[str, Path]]:
    plan: list[tuple[str, Path]] = []
    if layout.data.is_dir():
        plan += [("gateway data", p) for p in sorted(layout.data.iterdir())]
    plan += [("ssh host key", p) for p in sorted(layout.ssh.glob("ssh_host_*"))]
    marker = layout.state / "firstboot.done"
    if marker.exists():
        plan.append(("first-boot marker", marker))
    home = layout.root / "home" / layout.user
    for name in (".bash_history", ".python_history", ".lesshst"):
        if (home / name).exists():
            plan.append(("shell history", home / name))
    if remove_authorized_keys and (home / ".ssh/authorized_keys").exists():
        plan.append(("SSH login keys", home / ".ssh/authorized_keys"))
    return plan


def seal(layout: Layout, *, yes: bool, remove_authorized_keys: bool = False,
         systemctl=True, say=print) -> int:
    """Take out of a master image everything that must differ per gateway.

    The machine id is EMPTIED, not deleted: systemd writes a new one into
    an empty /etc/machine-id at boot, and a missing file can instead be
    taken as a first boot of the whole OS, with presets re-applied.

    The units are disabled as well as stopped. A clone must not poll a
    machine nobody has told it about.
    """
    plan = seal_plan(layout, remove_authorized_keys)
    home_keys = layout.root / "home" / layout.user / ".ssh/authorized_keys"
    say("SEAL removes this machine's identity so that clones get their own:")
    for what, path in plan:
        say(f"  remove  {what:<18} {path}")
    say(f"  empty   machine id         {layout.machine_id}")
    say(f"  disable {', '.join(ENABLE)}")
    if home_keys.exists() and not remove_authorized_keys:
        n = sum(1 for line in home_keys.read_text().splitlines() if line.strip())
        say(f"  KEEP    {n} SSH login key(s) in {home_keys}")
        say("          Every clone will accept them. That is how you reach a")
        say("          clone at all with passwords off -- and it is also one")
        say("          person's key on every gateway. Use")
        say("          --remove-authorized-keys for console-only clones.")
    if not yes:
        say("")
        say("Nothing was changed. Run again with --yes to do it, then power")
        say("the machine off and take the image BEFORE it boots again.")
        return 1

    if systemctl:
        subprocess.run(["systemctl", "disable", "--now", *ENABLE], check=False)
    for _, path in plan:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    if layout.machine_id.exists():
        layout.machine_id.write_text("")
    say("")
    say("Sealed. POWER OFF NOW (sudo poweroff) and take the image before the")
    say("next boot: the first boot makes new SSH host keys and a new machine")
    say("id, and an image taken after that carries them to every clone.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", default="/", help=argparse.SUPPRESS)
    parser.add_argument("--user", default=None,
                        help="the account the gateway runs as (default: the "
                        "owner of /var/lib/nimasas/poller, else whoever ran sudo)")
    sub = parser.add_subparsers(dest="command", required=True)
    i = sub.add_parser("install", help="put this checkout in place as a release")
    i.add_argument("--version", default=None,
                   help="release name (default: today's date and the commit)")
    sub.add_parser("status", help="what is installed (read-only)")
    s = sub.add_parser("seal", help="strip per-gateway identity before imaging")
    s.add_argument("--yes", action="store_true", help="actually do it")
    s.add_argument("--remove-authorized-keys", action="store_true",
                   help="also remove the SSH login keys (clones are then "
                   "reachable from the console only)")
    args = parser.parse_args(argv)

    user = args.user
    if user is None:
        data = Path(args.root) / "var/lib/nimasas/poller"
        try:
            user = pwd.getpwuid(data.stat().st_uid).pw_name
        except (OSError, KeyError):
            user = None
        if user in (None, "root"):
            user = os.environ.get("SUDO_USER") or "nima"
    layout = Layout(args.root, user)

    if args.command == "status":
        return status(layout)
    if args.root == "/" and os.geteuid() != 0:
        print("Run this with sudo: it writes under /opt, /etc and /var/lib.",
              file=sys.stderr)
        return 1
    if args.command == "install":
        try:
            pwd.getpwnam(user)
        except KeyError:
            print(f"There is no account {user!r} on this machine; name one "
                  "with --user.", file=sys.stderr)
            return 2
        return install(layout, REPO, args.version or default_version(REPO))
    return seal(layout, yes=args.yes,
                remove_authorized_keys=args.remove_authorized_keys)


if __name__ == "__main__":
    sys.exit(main())
