"""A release of the gateway's code: how it is packed, named, signed, checked
and unpacked. Used by all three parties to an update.

    the server      packs a checkout, signs it, hands it out in pieces
    the client      checks the signature before it downloads a byte, and
                    the hash when it has them all
    the root step   checks both AGAIN, then unpacks

Operator, 2026-11-30: gateways have no internet, the server relays every
update, the signing key is on the server, and "server is the unique
authority". So the key that signs a release is the pool-signing key the
gateway already holds the public half of. No new key to distribute, and
one more thing that key authorises: validation numbers, key rotations,
and now the code itself. Whoever holds it holds the floor. That was
already true.

WHAT IS SIGNED is not the archive but a short statement about it: the
version, its size and its SHA-256. The statement is what travels in the
offer, so the gateway can refuse a release BEFORE downloading it, and the
hash ties the bytes to the statement afterwards.

Nothing here opens a socket or touches systemd.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import tarfile
from pathlib import Path

from gateway import ed25519

PREFIX = b"NIMASAS-RELEASE-v1\0"
# The same rule as deploy/install_gateway.py and the image's own updater:
# a version becomes a folder name under /opt/nimasas/releases.
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# A release of this project is under a megabyte. Sixty-four is room for it
# to grow tenfold several times and still far below anything that could
# fill a gateway's disk.
MAX_BYTES = 64 * 1024 * 1024
# What an archive must contain to be a gateway at all. A release without
# its own installer cannot install itself, and one without the client
# cannot be told to do anything ever again.
REQUIRED = ("deploy/install_gateway.py", "gateway/client.py",
            "gateway/release.py", "gateway/update.py",
            "examples/sql_poll_logger.py", "deploy/nimasas-poller.service")
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "tests"}
SKIP_SUFFIXES = (".pyc", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm",
                 ".linkkey.json", ".key")
SKIP_NAMES = {"gateway.ini"}
# NEVER SENT TO A GATEWAY, whatever folder is packed. The server program
# is not something a gateway runs, and since 2026-12-01 it is not public
# either. Skipped here as well as kept out of the folder, because the day
# somebody packs the wrong folder is the day this line matters.
SKIP_FILES = {"gateway/service.py", "gateway/segments.py",
              "gateway/clocks.py", "gateway/audit.py"}
# What marks a folder as the PRIVATE repository. Packing that folder as
# it stands would send the project's private documents and lab apparatus
# to every gateway; `build_from_private` is the way to pack it.
PRIVATE_MARKERS = ("docs/private", "deploy/mirror_to_public.py")


class ReleaseError(Exception):
    """This release must not be installed; str() says why."""


def check_version(version) -> str:
    if not isinstance(version, str) or not VERSION_RE.match(version) \
            or version.startswith("."):
        raise ReleaseError(f"{version!r} is not a release name: letters, "
                           "digits, dot, dash and underscore, at most 64")
    return version


def statement(version: str, size: int, sha256_hex: str) -> bytes:
    """The bytes that are signed. Starts with 'N' like a rotation message
    and unlike a pool batch (which starts with a zero byte); the text
    after it differs from the rotation's, so no signature made for one
    purpose can be presented for another."""
    check_version(version)
    digest = bytes.fromhex(sha256_hex)
    if len(digest) != 32:
        raise ReleaseError("a SHA-256 is 32 bytes")
    if isinstance(size, bool) or not isinstance(size, int) \
            or not 0 < size <= MAX_BYTES:
        raise ReleaseError(f"a release is 1 to {MAX_BYTES} bytes, not {size!r}")
    name = version.encode("ascii")
    return (PREFIX + bytes([len(name)]) + name + size.to_bytes(8, "big")
            + digest)


def sign(seed: bytes, version: str, data: bytes) -> dict:
    """SERVER. The offer's manifest for these bytes."""
    digest = hashlib.sha256(data).hexdigest()
    return {"version": version, "size": len(data), "sha256": digest,
            "signature": ed25519.sign(seed, statement(version, len(data),
                                                      digest)).hex()}


def check_manifest(public_key: bytes, manifest) -> dict:
    """Is this a statement the server made? Returns it, cleaned. Raises
    ReleaseError otherwise. Needs no archive: this is the check made
    before anything is downloaded."""
    try:
        version, size = manifest["version"], manifest["size"]
        digest, signature = manifest["sha256"], bytes.fromhex(manifest["signature"])
        message = statement(version, size, digest)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise ReleaseError(f"malformed release manifest: {e}") from e
    if not ed25519.verify(public_key, message, signature):
        raise ReleaseError(f"release {version} is NOT signed by this "
                           "gateway's server")
    return {"version": version, "size": size, "sha256": digest,
            "signature": manifest["signature"]}


def check_archive(public_key: bytes, manifest, data: bytes) -> dict:
    """The manifest is the server's AND these are the bytes it describes."""
    clean = check_manifest(public_key, manifest)
    if len(data) != clean["size"]:
        raise ReleaseError(f"release {clean['version']} should be "
                           f"{clean['size']} bytes and is {len(data)}")
    if hashlib.sha256(data).hexdigest() != clean["sha256"]:
        raise ReleaseError(f"release {clean['version']} does not match its "
                           "signed hash")
    return clean


# --- packing (server) ------------------------------------------------------

def is_private_checkout(source: str | os.PathLike) -> bool:
    root = Path(source)
    return any((root / marker).exists() for marker in PRIVATE_MARKERS)


def _wanted(relative: Path) -> bool:
    if any(part in SKIP_DIRS for part in relative.parts):
        return False
    if relative.as_posix() in SKIP_FILES:
        return False
    name = relative.name
    return name not in SKIP_NAMES and not name.endswith(SKIP_SUFFIXES)


def pack(source: str | os.PathLike, version: str) -> bytes:
    """A checkout as one archive, the same bytes every time for the same
    files: sorted, no owner, no timestamps. Regular files only.

    Refuses a tree that is not a whole gateway (REQUIRED). Pack the PUBLIC
    checkout: this takes everything it is pointed at, and a gateway should
    be sent what a gateway runs.
    """
    check_version(version)
    root = Path(source)
    if is_private_checkout(root):
        raise ReleaseError(
            f"{root} is the PRIVATE repository. Packed as it stands it "
            "would send private documents and lab tools to gateways. Run "
            "`release add` with NO folder: the server then builds the "
            "release from this checkout through the same list that decides "
            "what may be published.")
    files = sorted(p for p in root.rglob("*")
                   if p.is_file() and not p.is_symlink()
                   and _wanted(p.relative_to(root)))
    have = {p.relative_to(root).as_posix() for p in files}
    missing = [r for r in REQUIRED if r not in have]
    if missing:
        raise ReleaseError(f"{root} is not a complete gateway checkout; "
                           f"missing {', '.join(missing)}")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=9,
                      format=tarfile.PAX_FORMAT) as archive:
        def add(name: str, content: bytes, mode: int) -> None:
            info = tarfile.TarInfo(f"nimasas-{version}/{name}")
            info.size, info.mode, info.mtime = len(content), mode, 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            archive.addfile(info, io.BytesIO(content))
        add("VERSION", (version + "\n").encode(), 0o644)
        for path in files:
            name = path.relative_to(root).as_posix()
            if name == "VERSION":
                continue
            add(name, path.read_bytes(),
                0o755 if name.endswith((".sh", ".py")) else 0o644)
    data = buffer.getvalue()
    # gzip writes the time into its header; fix it so two packs agree.
    data = data[:4] + bytes(4) + data[8:]
    if len(data) > MAX_BYTES:
        raise ReleaseError(f"the archive is {len(data)} bytes, over the "
                           f"{MAX_BYTES} limit")
    return data


def build_from_private(private_root: str | os.PathLike, workdir: str | os.PathLike,
                       *, python: str | None = None) -> Path:
    """Lay out, in `workdir`, exactly what a gateway should be sent, from
    the PRIVATE checkout the server itself runs from. Returns that folder,
    ready for `pack`.

    Operator, 2026-12-01: "build packing from the private folder". Until
    then the laptop kept a second clone of the public repository only so
    that `release add` had something safe to pack, and the release was as
    fresh as the last time somebody remembered to pull it.

    WHAT DECIDES THE CONTENTS is deploy/mirror_to_public.py (not
    mirrored), the same
    allowlist, exclusions and secrets scan that decide what may be
    published. It is run as a program, not imported, so nothing about it
    has to be kept in step here: if the mirror would refuse a file, so
    does this, and a gateway is never sent something that could not have
    been made public. `pack` then drops the server program on top.
    """
    import subprocess
    import sys as _sys
    root = Path(private_root)
    script = root / "deploy" / "mirror_to_public.py"
    if not script.is_file():
        raise ReleaseError(
            f"{root} has no deploy/mirror_to_public.py, so it is not the "
            "private checkout and cannot build a release from itself. Give "
            "`release add` a folder holding the gateway code instead.")
    out = Path(workdir) / "gateway-release"
    out.mkdir(parents=True, exist_ok=True)
    try:
        done = subprocess.run(
            [python or _sys.executable, str(script), str(out), "--root",
             str(root)], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        raise ReleaseError(f"could not run the mirror script: {e}") from e
    if done.returncode != 0 or not (out / "gateway" / "client.py").is_file():
        tail = "\n".join((done.stdout + done.stderr).strip().splitlines()[-12:])
        raise ReleaseError(
            "the mirror script refused to lay out a release, so nothing "
            f"was packed. It said:\n{tail}")
    return out


# --- unpacking (the root step) ---------------------------------------------

def unpack(data: bytes, destination: str | os.PathLike, version: str) -> Path:
    """Unpack into `destination`, which must not exist, and return it.

    EVERY MEMBER IS CHECKED BEFORE ANY IS WRITTEN, and by this code rather
    than by tarfile's own filters, which the Python on a gateway may be
    too old to have. This runs as root on bytes that arrived over a
    network: only regular files and directories, only under the one
    top-level folder the version names, no absolute path, no "..", no
    link of either kind, no device.
    """
    check_version(version)
    target = Path(destination)
    if target.exists():
        raise ReleaseError(f"{target} already exists")
    top = f"nimasas-{version}"
    plan: list[tuple[str, tarfile.TarInfo]] = []
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError) as e:
        raise ReleaseError(f"not a readable archive: {e}") from e
    with archive:
        try:
            members = archive.getmembers()
        except (tarfile.TarError, OSError, EOFError) as e:
            raise ReleaseError(f"not a readable archive: {e}") from e
        total = 0
        for member in members:
            parts = Path(member.name).parts
            if (member.name.startswith(("/", "\\")) or ".." in parts
                    or not parts or parts[0] != top or "\\" in member.name):
                raise ReleaseError(f"unsafe path in the archive: {member.name!r}")
            if not (member.isfile() or member.isdir()):
                raise ReleaseError(f"{member.name!r} is not a plain file or "
                                   "directory (a link or a device)")
            total += member.size
            if total > 8 * MAX_BYTES:
                raise ReleaseError("the archive unpacks to far more than it "
                                   "should")
            if member.isfile() and len(parts) > 1:
                plan.append(("/".join(parts[1:]), member))
        names = {name for name, _ in plan}
        missing = [r for r in REQUIRED if r not in names]
        if missing:
            raise ReleaseError("the archive is not a complete gateway; "
                               f"missing {', '.join(missing)}")
        stated = next((archive.extractfile(m).read().decode("ascii", "replace")
                       .strip() for name, m in plan if name == "VERSION"), None)
        if stated != version:
            raise ReleaseError(f"the archive says it is {stated!r}, not "
                               f"{version!r}")
        target.mkdir(parents=True)
        for name, member in plan:
            out = target / name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(archive.extractfile(member).read())
            out.chmod(0o755 if member.mode & 0o100 else 0o644)
    return target


# --- what a release CONTAINS, as one number (the audit) ---------------------
#
# Operator, 2026-12-01: after a suspected compromise of the server, how do
# we know what code a gateway is running? The server's own list of what it
# sent is in the database an intruder could have rewritten. So a release
# is described by a RECORD -- every file's SHA-256 and one digest over all
# of them -- that is written when the release is made and KEPT OFF THE
# SERVER. A gateway works out the same digest from the files it is
# actually running from. Record and gateway agree, or they do not.
#
# WHAT THIS CANNOT PROVE. The gateway does its own arithmetic. A gateway
# whose code was replaced by someone careful reports whatever digest they
# choose, and compiled files under __pycache__ are not compared at all.
# Agreement rules out the ordinary cases (a file edited by hand, a
# half-applied update, a release nobody recorded); it does not make a
# box that ran an intruder's code as root trustworthy again. That needs
# the image written afresh.

def content_digest(files: dict) -> str:
    """One digest for a set of files: {name: sha256 hex} -> hex. The same
    for the same names and contents, whatever order they were found in."""
    whole = hashlib.sha256()
    for name in sorted(files):
        whole.update(name.encode("utf-8") + b"\0" + files[name].encode("ascii")
                     + b"\n")
    return whole.hexdigest()


def archive_files(data: bytes, version: str) -> dict:
    """{name: sha256} for every file in a release archive, named as it
    will be under /opt/nimasas/releases/<version>."""
    top = f"nimasas-{check_version(version)}"
    files: dict = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for member in archive.getmembers():
                parts = Path(member.name).parts
                if member.isfile() and len(parts) > 1 and parts[0] == top:
                    files["/".join(parts[1:])] = hashlib.sha256(
                        archive.extractfile(member).read()).hexdigest()
    except (tarfile.TarError, OSError, EOFError) as e:
        raise ReleaseError(f"not a readable archive: {e}") from e
    return files


def tree_files(folder: str | os.PathLike) -> dict:
    """{name: sha256} for an INSTALLED release folder. Python's compiled
    files are left out (they are made on the gateway, not sent); anything
    that is not a plain file is listed with what it is instead of a hash,
    so a link planted in the tree cannot pass as nothing."""
    root = Path(folder)
    files: dict = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if "__pycache__" in relative.parts or path.name.endswith(".pyc"):
            continue
        if path.is_symlink():
            files[relative.as_posix()] = "symlink"
        elif path.is_file():
            files[relative.as_posix()] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return files


def record(version: str, data: bytes) -> dict:
    """What to keep off the server about one release."""
    files = archive_files(data, version)
    return {"version": version, "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "content_digest": content_digest(files), "files": files}


def compare_files(expected: dict, found: dict) -> list[str]:
    """What differs between a record's files and a tree's, in words."""
    out = [f"CHANGED  {n}" for n in sorted(expected)
           if n in found and found[n] != expected[n]]
    out += [f"MISSING  {n}" for n in sorted(expected) if n not in found]
    out += [f"EXTRA    {n}" for n in sorted(found) if n not in expected]
    return out


def running_digest(module_file: str = __file__) -> str | None:
    """The content digest of the tree this code is running from, or None
    for a plain checkout (no VERSION file) or a tree that cannot be read."""
    if running_version(module_file) is None:
        return None
    try:
        return content_digest(
            tree_files(Path(module_file).resolve().parent.parent))
    except OSError:
        return None


def running_version(module_file: str = __file__) -> str | None:
    """The release this code is running from: the VERSION file at the top
    of its tree. None for a plain checkout, which has none."""
    try:
        text = (Path(module_file).resolve().parent.parent / "VERSION").read_text()
    except OSError:
        return None
    text = text.strip()
    return text if VERSION_RE.match(text) else None


def main(argv=None) -> int:
    """`python3 -m gateway.release digest [folder] [--record FILE]`

    ON A GATEWAY: what code is installed here, as one digest, for
    comparing with the record kept off the server. With --record, the
    comparison is made here and every differing file is named.
    """
    import argparse
    import json
    parser = argparse.ArgumentParser(description=main.__doc__.split("\n\n")[1])
    parser.add_argument("command", choices=["digest"])
    parser.add_argument("folder", nargs="?", default="/opt/nimasas/current",
                        help="an installed release (default: the one running)")
    parser.add_argument("--record", help="a <version>.release-record.json "
                        "brought to this gateway from OFF the server")
    args = parser.parse_args(argv)
    folder = Path(args.folder)
    try:
        version = (folder / "VERSION").read_text().strip()
        files = tree_files(folder)
    except OSError as e:
        print(f"cannot read a release in {folder}: {e}")
        return 2
    digest = content_digest(files)
    print(f"release  {version}")
    print(f"digest   {digest}   ({len(files)} files)")
    if not args.record:
        return 0
    try:
        wanted = json.loads(Path(args.record).read_text())
        expected, named = wanted["files"], wanted["version"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"cannot read the record {args.record}: {e}")
        return 2
    if named != version:
        print(f"DIFFERENT RELEASE: the record is for {named}")
    differences = compare_files(expected, files)
    if not differences and named == version:
        print(f"MATCHES the record for {named}: every file is the one "
              "that was released.")
        return 0
    for line in differences:
        print(f"  {line}")
    print(f"DOES NOT MATCH the record: {len(differences)} file(s) differ.")
    return 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
