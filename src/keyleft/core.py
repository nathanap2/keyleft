"""Replace files by small key stubs; the encrypted content lives on an rclone remote.

A stub `<name>.keyleft` holds everything needed to get `<name>` back: where its
encrypted copy is stored, the random key that decrypts it, and the hash of the
original. Each file gets its own key, so a stub is self-sufficient.

Files are processed in batches: a batch is encrypted into a staging directory and
moved with a single rclone call, because each rclone call costs seconds of
connection setup on cloud remotes.
"""

import hashlib
import json
import os
import secrets
import shlex
import subprocess
import tempfile
import tomllib
import uuid
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

SUFFIX = ".keyleft"
TMP_SUFFIX = ".keyleft-tmp"
STUB_VERSION = 1

Report = Callable[[str], None]


class KeyleftError(Exception):
    pass


@dataclass
class Stub:
    remote: str
    key: str
    sha256: str
    size: int
    encrypted_size: int


# ---------------------------------------------------------------- external tools

def _run(cmd: list[str], *, stream: bool = False, **kwargs) -> subprocess.CompletedProcess:
    """Run a command, raising on failure. With stream=True its stderr (progress) goes to ours."""
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True,
                          stderr=None if stream else subprocess.PIPE, **kwargs)
    if proc.returncode != 0:
        detail = "" if stream else f": {proc.stderr.strip()}"
        raise KeyleftError(f"{cmd[0]} {cmd[1]} failed ({proc.returncode}){detail}")
    return proc


def _gpg(args: list[str], key: str) -> None:
    """Run gpg with the passphrase passed through a pipe (never on the command line)."""
    r, w = os.pipe()
    try:
        os.write(w, key.encode())
        os.close(w)
        _run(["gpg", "--batch", "--yes", "--quiet", "--pinentry-mode", "loopback",
              "--no-symkey-cache", "--passphrase-fd", str(r), *args], pass_fds=(r,))
    finally:
        os.close(r)


def _encrypt(src: Path, dst: Path, key: str) -> None:
    _gpg(["--symmetric", "--cipher-algo", "AES256", "--output", str(dst), str(src)], key)


def _decrypt(src: Path, dst: Path, key: str) -> None:
    _gpg(["--decrypt", "--output", str(dst), str(src)], key)


def _split_remote(remote: str) -> tuple[str, str]:
    """'gdrive:a/b/x.gpg' -> ('gdrive:a/b', 'x.gpg')."""
    cut = max(remote.rfind("/"), remote.rfind(":"))
    return remote[: cut + 1].rstrip("/") or remote[: cut + 1], remote[cut + 1:]


def _join_remote(base: str, name: str) -> str:
    base = base.rstrip("/")
    return f"{base}{name}" if base.endswith(":") else f"{base}/{name}"


def _rclone_transfer(src_dir: str, dst_dir: str, names: list[str], staging: Path) -> None:
    """Copy the named files from src_dir to dst_dir in one rclone call."""
    listing = staging / ".files"
    listing.write_text("".join(n + "\n" for n in names))
    try:
        _run(["rclone", "copy", src_dir, dst_dir, "--files-from-raw", str(listing),
              "--no-traverse", "--stats", "30s", "--stats-one-line",
              "--stats-log-level", "NOTICE"], stream=True)
    finally:
        listing.unlink()


class _RemoteSizes:
    """Sizes of objects on the remote, listing each remote directory once."""

    def __init__(self):
        self._dirs: dict[str, dict[str, int]] = {}

    def get(self, remote: str, refresh: bool = False) -> int | None:
        d, name = _split_remote(remote)
        if refresh or d not in self._dirs:
            proc = subprocess.run(["rclone", "lsjson", "--files-only", d], capture_output=True, text=True)
            if proc.returncode == 3:  # directory not found: nothing uploaded there yet
                entries = []
            elif proc.returncode != 0:
                raise KeyleftError(f"rclone lsjson failed ({proc.returncode}): {proc.stderr.strip()}")
            else:
                entries = json.loads(proc.stdout)
            self._dirs[d] = {e["Name"]: e["Size"] for e in entries}
        return self._dirs[d].get(name)


# ---------------------------------------------------------------- stubs

def _manual_command(remote: str, key: str) -> str:
    return (f"rclone cat {shlex.quote(remote)} | gpg --batch --pinentry-mode loopback "
            f"--passphrase {shlex.quote(key)} --decrypt > FILE")


def write_stub(path: Path, stub: Stub) -> None:
    text = (
        "# keyleft stub: the original file is stored encrypted at the remote below.\n"
        "# Keep this file safe: it holds the only copy of the decryption key.\n"
        "# Restore with keyleft:  keyleft fetch <this file>\n"
        f"# Restore by hand:       {_manual_command(stub.remote, stub.key)}\n"
        f"version = {STUB_VERSION}\n"
        f"remote = {json.dumps(stub.remote)}\n"
        f"key = {json.dumps(stub.key)}\n"
        f"sha256 = {json.dumps(stub.sha256)}\n"
        f"size = {stub.size}\n"
        f"encrypted_size = {stub.encrypted_size}\n"
    )
    tmp = path.with_name(f".{path.name}{TMP_SUFFIX}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_stub(path: Path) -> Stub:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != STUB_VERSION:
        raise KeyleftError(f"{path}: unsupported stub version {data.get('version')!r}")
    return Stub(data["remote"], data["key"], data["sha256"], data["size"], data["encrypted_size"])


def _stub_path(path: Path) -> Path:
    return path.with_name(path.name + SUFFIX)


def _target_path(stub_path: Path) -> Path:
    return stub_path.with_name(stub_path.name[: -len(SUFFIX)])


# ---------------------------------------------------------------- helpers

def _hash(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _batches(items: list, size_of: Callable, max_bytes: int) -> Iterator[list]:
    batch, total = [], 0
    for item in items:
        if batch and total + size_of(item) > max_bytes:
            yield batch
            batch, total = [], 0
        batch.append(item)
        total += size_of(item)
    if batch:
        yield batch


def _staging(staging_root: Path):
    staging_root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=staging_root, prefix="batch-")


# ---------------------------------------------------------------- operations

def stash(files: list[Path], remote_base: str, staging_root: Path, batch_bytes: int,
          max_batches: int | None, report: Report) -> None:
    """Upload files encrypted, write their stubs, delete them.

    Stubs are written before uploading and originals deleted only once the upload is
    verified, so an interrupted run leaves no orphan: on the next run, a file whose stub
    points to an object already on the remote is just dropped, the others are re-sent.
    """
    sizes = _RemoteSizes()
    todo: list[tuple[Path, str, int, Stub | None]] = []
    for path in files:
        digest, size = _hash(path)
        stub_path = _stub_path(path)
        old = read_stub(stub_path) if stub_path.exists() else None
        if old and (old.sha256, old.size) == (digest, size):
            remote_size = sizes.get(old.remote)
            if remote_size is None:  # stub written, upload never completed
                todo.append((path, digest, size, None))
                continue
            if remote_size != old.encrypted_size:
                raise KeyleftError(f"{path}: remote copy {old.remote} does not match its stub")
            path.unlink()
            report(f"{path}: already stored, local copy removed")
        else:
            todo.append((path, digest, size, old))

    batches = list(_batches(todo, lambda t: t[2], batch_bytes))
    if max_batches is not None and len(batches) > max_batches:
        report(f"{len(batches)} batches to do, stopping after {max_batches}")
        batches = batches[:max_batches]
    for n, batch in enumerate(batches, 1):
        report(f"batch {n}/{len(batches)}: encrypting {len(batch)} files")
        with _staging(staging_root) as tmp:
            staging = Path(tmp)
            prepared = []
            for path, digest, size, old in batch:
                key = secrets.token_urlsafe(32)
                name = uuid.uuid4().hex + ".gpg"
                _encrypt(path, staging / name, key)
                stub = Stub(_join_remote(remote_base, name), key, digest, size,
                            (staging / name).stat().st_size)
                prepared.append((path, stub, old))

            for path, stub, old in prepared:
                write_stub(_stub_path(path), stub)
                if old:  # the stub no longer points to the previous version: drop it
                    _run(["rclone", "deletefile", old.remote])

            report(f"batch {n}/{len(batches)}: uploading")
            _rclone_transfer(str(staging), remote_base, [_split_remote(s.remote)[1] for _, s, _ in prepared],
                             staging)
            for i, (path, stub, _) in enumerate(prepared):
                if sizes.get(stub.remote, refresh=i == 0) != stub.encrypted_size:
                    raise KeyleftError(f"{path}: upload of {stub.remote} could not be verified")

        for path, stub, old in prepared:
            path.unlink()
            report(f"{path}: {'changed since last stash, re-uploaded' if old else 'stashed'}")


def fetch(stub_paths: list[Path], staging_root: Path, batch_bytes: int,
          max_batches: int | None, report: Report) -> None:
    """Download and decrypt the files behind stubs, next to them. Stubs are kept."""
    todo: list[tuple[Path, Stub]] = []
    for stub_path in stub_paths:
        stub = read_stub(stub_path)
        target = _target_path(stub_path)
        if target.exists():
            if _hash(target) != (stub.sha256, stub.size):
                raise KeyleftError(f"{target} exists and differs from the stashed version; not overwriting")
            report(f"{target}: already present")
        else:
            todo.append((stub_path, stub))

    batches = list(_batches(todo, lambda t: t[1].encrypted_size, batch_bytes))
    if max_batches is not None and len(batches) > max_batches:
        report(f"{len(batches)} batches to do, stopping after {max_batches}")
        batches = batches[:max_batches]
    for n, batch in enumerate(batches, 1):
        report(f"batch {n}/{len(batches)}: downloading {len(batch)} files")
        with _staging(staging_root) as tmp:
            staging = Path(tmp)
            by_dir = defaultdict(list)
            for _, stub in batch:
                d, name = _split_remote(stub.remote)
                by_dir[d].append(name)
            for d, names in by_dir.items():
                _rclone_transfer(d, str(staging), names, staging)

            for stub_path, stub in batch:
                target = _target_path(stub_path)
                plain = target.with_name(f".{target.name}{TMP_SUFFIX}")
                try:
                    _decrypt(staging / _split_remote(stub.remote)[1], plain, stub.key)
                    if _hash(plain) != (stub.sha256, stub.size):
                        raise KeyleftError(f"{stub_path}: decrypted content does not match the stub's hash")
                    os.replace(plain, target)
                finally:
                    plain.unlink(missing_ok=True)
                report(f"{target}: fetched")


# ---------------------------------------------------------------- tree walking

def _walk(paths: list[Path]):
    """Yield (path, explicitly_given) for every file under the given paths."""
    for p in paths:
        if p.is_dir():
            for root, dirs, files in os.walk(p):
                dirs.sort()
                for name in sorted(files):
                    yield Path(root) / name, False
        else:
            yield p, True


def files_to_stash(paths: list[Path]) -> list[Path]:
    out = []
    for p, explicit in _walk(paths):
        if p.name.endswith((SUFFIX, TMP_SUFFIX)):
            if explicit:
                raise KeyleftError(f"{p}: is a keyleft file, not something to stash")
            continue
        if p.is_symlink() or not p.is_file():
            raise KeyleftError(f"{p}: not a regular file")
        out.append(p)
    return out


def stubs_to_fetch(paths: list[Path]) -> list[Path]:
    out = []
    for p, explicit in _walk(paths):
        if p.name.endswith(SUFFIX):
            out.append(p)
        elif explicit:
            raise KeyleftError(f"{p}: not a {SUFFIX} stub")
    return out
