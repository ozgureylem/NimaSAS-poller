"""The step that installs a release the server sent. Runs as root.

    python3 -m gateway.update apply

Started by systemd (deploy/nimasas-release-apply.path) when the gateway
client writes updates/request.json into the data directory. The client is
an unprivileged, sandboxed process: it can receive a release and ask for
it, and that is all. Everything that needs root is here, it is one fixed
action, and it takes nothing from the request but a version name.

WHAT THIS DOES NOT TRUST: the client. The archive and the request sit in
a directory the client can write, so both are checked again here, from
nothing -- the signature on the server's statement, then the bytes
against it. The public key they are checked with is PINNED in
/etc/nimasas the first time it is used, in a file only root can write. A
client that has been taken over can ask for an update; it cannot get one
installed that the server did not sign.

WHAT HAPPENS, in order, and what each failure leaves behind:

    check the request and the archive     nothing changed
    unpack beside the releases            nothing changed
    the NEW release installs itself       `current` now points at it
    restart the services that were on
    wait, then ask systemd if they are up
        yes -> done
        no  -> back to the previous release, units restored, restarted

The new release's own installer does the installing (it knows what its
unit files need). That means a release's deploy/install_gateway.py must
keep `Layout(root, user)` and `install(layout, repo, version, *, chown,
reload, say)`: the OLD release calls them on the NEW one.

The outcome is written to updates/result.json for the client, which
reports it to the server as an alert when it is next connected.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pwd
import shutil
import subprocess
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gateway import ed25519, release  # noqa: E402

SERVICES = ("nimasas-poller.service", "nimasas-gateway-client.service")
# What a restart request may name, and nothing else: the request carries
# these short words, never a unit name, so nothing a client writes can
# reach `systemctl` as an argument.
RESTARTABLE = {"poller": "nimasas-poller.service",
               "client": "nimasas-gateway-client.service"}
# A restarted service is asked after this long whether it is still up.
RESTART_WAIT_S = 10.0
# How long the restarted services are given before they are judged. The
# poller's own start includes clearing a stuck event mode and reading the
# cabinet's identity; twenty seconds is past that and short enough that a
# bad release is off the floor quickly.
HEALTH_WAIT_S = 20.0


def _systemctl(*args: str) -> tuple[int, str]:
    try:
        done = subprocess.run(["systemctl", *args], capture_output=True,
                              text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    return done.returncode, (done.stdout + done.stderr).strip()


def _load_installer(tree: Path):
    path = tree / "deploy" / "install_gateway.py"
    spec = importlib.util.spec_from_file_location(
        f"_install_gateway_{abs(hash(str(tree)))}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _public_key(root: Path, data: Path) -> bytes:
    """The server's public key, pinned on first use.

    The key file beside the database is the client's and the client can
    rewrite it. So the first key this step ever verifies with is copied
    to /etc/nimasas, and from then on that copy is the only one believed.
    A gateway deliberately moved to another server needs the pin removed
    by root, which is the right amount of ceremony for changing who may
    replace its code.
    """
    pin = root / "etc/nimasas/server_public_key"
    try:
        key = bytes.fromhex(pin.read_text().strip())
        if len(key) == ed25519.PUBLIC_KEY_BYTES:
            return key
    except (OSError, ValueError):
        pass
    try:
        keyfile = json.loads(next(data.glob("*.linkkey.json")).read_text())
        key = bytes.fromhex(keyfile["server_public_key"])
    except (StopIteration, OSError, ValueError, KeyError, TypeError) as e:
        raise release.ReleaseError(
            "this gateway has no server public key to check a release "
            f"with ({type(e).__name__}); it has not been commissioned") from e
    if len(key) != ed25519.PUBLIC_KEY_BYTES:
        raise release.ReleaseError("the server public key is the wrong length")
    pin.parent.mkdir(parents=True, exist_ok=True)
    pin.write_text(key.hex() + "\n")
    pin.chmod(0o644)
    return key


def _current(opt: Path) -> str | None:
    link = opt / "current"
    return Path(os.readlink(link)).name if link.is_symlink() else None


def _switch(opt: Path, version: str) -> None:
    new = opt / "current.new"
    if new.is_symlink() or new.exists():
        new.unlink()
    new.symlink_to(opt / "releases" / version)
    os.replace(new, opt / "current")


def apply(root: str | os.PathLike = "/", *, systemctl=_systemctl,
          sleep=time.sleep, health_wait: float = HEALTH_WAIT_S,
          restart_wait: float = RESTART_WAIT_S,
          real_system: bool | None = None, say=print) -> int:
    root = Path(root)
    real = (str(root) == "/") if real_system is None else real_system
    data = root / "var/lib/nimasas/poller"
    updates = data / "updates"
    request_path = updates / "request.json"
    opt = root / "opt/nimasas"
    units_dir = root / "etc/systemd/system"
    owner = data.stat().st_uid if data.exists() else 0

    what = "update"

    def finish(outcome: str, detail: str, version=None, previous=None) -> int:
        say(f"{what} {outcome}: {detail}")
        try:
            updates.mkdir(parents=True, exist_ok=True)
            result = updates / "result.json"
            result.write_text(json.dumps({
                "what": what,
                "version": version, "outcome": outcome, "detail": detail,
                "previous": previous,
                "at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}))
            if real:
                os.chown(result, owner, -1)
        except OSError as e:
            say(f"could not write the result: {e}")
        # Removed LAST and always: while it exists systemd starts this
        # again, and a request that failed once fails the same way forever.
        try:
            request_path.unlink()
        except OSError:
            pass
        return 0 if outcome == "done" else 1

    try:
        request = json.loads(request_path.read_text())
        if not isinstance(request, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as e:
        return finish("refused", f"unreadable request: {e}")

    if request.get("action") == "reboot":
        # THE WHOLE BOX, and only when the server asks. Operator,
        # 2026-12-09: "Power cycle is a reboot. Service restart will
        # already be exhausted when server asks for a reboot". It is the
        # rung above a service restart: the kernel's serial driver, the
        # USB adapter and everything else start again from nothing.
        #
        # THE REQUEST IS REMOVED BEFORE THE REBOOT, by `finish`. Left in
        # place it would be found again at the next start and this box
        # would reboot for ever.
        #
        # Takes nothing from the request: there is no name, path or
        # argument in it for a client to choose.
        what = "reboot"
        code = finish("done", "rebooting now, at the server's request")
        failed, said = systemctl("reboot")
        if failed:
            return finish("failed", f"systemd would not reboot: {said}")
        return code

    if request.get("action") == "restart":
        # NO NEW CODE, NO FILES, NO SIGNATURE: this restarts services that
        # are already installed and already enabled, and does nothing
        # else. The server asks for it when a poller is running and wrong
        # (operator, 2026-11-30: forced, at any time, because a
        # misbehaving poller's credit figure cannot be relied on). It
        # will not START a service nobody enabled.
        what = "restart"
        names = request.get("services")
        if (not isinstance(names, list) or not names
                or any(n not in RESTARTABLE for n in names)):
            return finish("refused", f"a restart names "
                          f"{' and/or '.join(sorted(RESTARTABLE))}, not {names!r}")
        chosen = [RESTARTABLE[n] for n in dict.fromkeys(names)]
        enabled = [s for s in chosen if systemctl("is-enabled", s)[0] == 0]
        skipped = [s for s in chosen if s not in enabled]
        if not enabled:
            return finish("refused", f"{', '.join(chosen)} "
                          f"{'is' if len(chosen) == 1 else 'are'} not enabled "
                          "on this gateway, so there is nothing to restart "
                          "(it has not been commissioned)")
        for service in enabled:
            systemctl("restart", service)
        sleep(restart_wait)
        down = [s for s in enabled if systemctl("is-active", s)[0] != 0]
        note = (f"; {', '.join(skipped)} not enabled, left alone"
                if skipped else "")
        if down:
            return finish("failed", f"restarted {', '.join(enabled)} and "
                          f"{', '.join(down)} did not stay up{note}. "
                          "`journalctl -u <unit>` on the gateway says why")
        return finish("done", f"restarted {', '.join(enabled)}; still "
                      f"running {restart_wait:.0f}s later{note}")

    try:
        version = release.check_version(request["version"])
    except (KeyError, TypeError, release.ReleaseError) as e:
        return finish("refused", f"unreadable request: {e}")
    previous = _current(opt)
    if previous == version:
        return finish("done", f"already running {version}", version, previous)

    staging = opt / "releases" / f".incoming-{version}"
    try:
        key = _public_key(root, data)
        manifest = json.loads((updates / f"{version}.json").read_text())
        archive = (updates / f"{version}.tar.gz").read_bytes()
        if manifest.get("version") != version:
            raise release.ReleaseError("the manifest is for another version")
        release.check_archive(key, manifest, archive)
        target = opt / "releases" / version
        if not target.exists():
            if staging.exists():
                shutil.rmtree(staging)
            release.unpack(archive, staging, version)
    except (OSError, ValueError, release.ReleaseError) as e:
        shutil.rmtree(staging, ignore_errors=True)
        return finish("refused", str(e), version, previous)

    # What to put back if the new release does not come up.
    saved_units = {p.name: p.read_text() for p in units_dir.glob("nimasas-*")
                   if p.is_file()} if units_dir.exists() else {}
    running = [s for s in SERVICES if systemctl("is-enabled", s)[0] == 0]

    try:
        user = pwd.getpwuid(owner).pw_name
    except KeyError:
        user = "root"
    lines: list[str] = []
    try:
        if target.exists():
            installer = _load_installer(target)
            layout = installer.Layout(root, user)
            installer.activate(layout, version, reload=real, say=lines.append)
        else:
            installer = _load_installer(staging)
            layout = installer.Layout(root, user)
            code = installer.install(layout, staging, version, chown=real,
                                     reload=real, say=lines.append)
            if code != 0:
                raise release.ReleaseError(
                    "the release's own installer refused: " + " ".join(lines))
    except Exception as e:           # noqa: BLE001 -- new code, as root
        shutil.rmtree(staging, ignore_errors=True)
        _restore(opt, units_dir, previous, saved_units, systemctl, real)
        return finish("failed", f"installing {version} raised "
                      f"{type(e).__name__}: {e}; still on {previous}",
                      version, previous)
    shutil.rmtree(staging, ignore_errors=True)

    for service in running:
        systemctl("restart", service)
    sleep(health_wait)
    down = [s for s in running if systemctl("is-active", s)[0] != 0]
    if down:
        _restore(opt, units_dir, previous, saved_units, systemctl, real)
        for service in running:
            systemctl("restart", service)
        return finish("failed", f"{', '.join(down)} did not stay up on "
                      f"{version} after {health_wait:.0f}s; rolled back to "
                      f"{previous}", version, previous)
    for name in (f"{version}.tar.gz", f"{version}.json"):
        try:
            (updates / name).unlink()
        except OSError:
            pass
    return finish("done", f"now running {version} (was {previous}); "
                  + (f"restarted {', '.join(running)}" if running else
                     "no service was enabled, so none was restarted"),
                  version, previous)


def _restore(opt: Path, units_dir: Path, previous, saved_units: dict,
             systemctl, real: bool) -> None:
    """Back to the release that was running, exactly as it was: its link
    and the unit files that were on disk before anything was touched."""
    if previous and (opt / "releases" / previous).is_dir():
        _switch(opt, previous)
    for name, text in saved_units.items():
        (units_dir / name).write_text(text)
    if real:
        systemctl("daemon-reload")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["apply"])
    parser.add_argument("--root", default="/", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.root == "/" and os.geteuid() != 0:
        print("This installs code under /opt and rewrites unit files; it "
              "is started by systemd as root, not by hand.", file=sys.stderr)
        return 1
    return apply(args.root)


if __name__ == "__main__":
    sys.exit(main())
