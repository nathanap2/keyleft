"""Replace files by small key stubs; the encrypted content lives on an rclone remote.

A stub `<name>.keyleft` holds everything needed to get `<name>` back: where its
encrypted copy is stored, the random key that decrypts it, and the hash of the
original. Each file gets its own key, so a stub is self-sufficient.
"""

import hashlib
import json
import os
import secrets
import shlex
import subprocess
import tomllib
import uuid
from dataclasses import dataclass
from pathlib import Path

SUFFIX = ".keyleft"
TMP_SUFFIXES = (".keyleft-tmp", ".keyleft-dl")
STUB_VERSION = 1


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

def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    if proc.returncode != 0:
        raise KeyleftError(f"{cmd[0]} failed ({proc.returncode}): {proc.stderr.strip()}")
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


def _remote_size(remote: str) -> int:
    info = json.loads(_run(["rclone", "lsjson", "--stat", remote]).stdout)
    return info["Size"]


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
    tmp = path.with_name(path.name + ".tmp")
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


# ---------------------------------------------------------------- operations

def _hash(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _join_remote(base: str, name: str) -> str:
    base = base.rstrip("/")
    return f"{base}{name}" if base.endswith(":") else f"{base}/{name}"


def stash_file(path: Path, remote_base: str) -> str:
    """Upload `path` encrypted, write its stub, delete it. Returns what was done."""
    stub_path = path.with_name(path.name + SUFFIX)
    digest, size = _hash(path)
    old = read_stub(stub_path) if stub_path.exists() else None

    if old and old.sha256 == digest and old.size == size:
        if _remote_size(old.remote) != old.encrypted_size:
            raise KeyleftError(f"{path}: remote copy {old.remote} does not match its stub")
        path.unlink()
        return "already stored, local copy removed"

    key = secrets.token_urlsafe(32)
    remote = _join_remote(remote_base, uuid.uuid4().hex + ".gpg")
    tmp = path.with_name(f".{path.name}{TMP_SUFFIXES[0]}")
    try:
        _encrypt(path, tmp, key)
        encrypted_size = tmp.stat().st_size
        _run(["rclone", "copyto", str(tmp), remote])
    finally:
        tmp.unlink(missing_ok=True)
    if _remote_size(remote) != encrypted_size:
        raise KeyleftError(f"{path}: uploaded size mismatch for {remote}")

    write_stub(stub_path, Stub(remote, key, digest, size, encrypted_size))
    path.unlink()
    if old:
        _run(["rclone", "deletefile", old.remote])
        return "changed since last stash, re-uploaded"
    return "stashed"


def fetch_stub(stub_path: Path) -> str:
    """Download and decrypt the file a stub points to, next to the stub. The stub is kept."""
    stub = read_stub(stub_path)
    target = stub_path.with_name(stub_path.name[: -len(SUFFIX)])
    if target.exists():
        if _hash(target) == (stub.sha256, stub.size):
            return "already present"
        raise KeyleftError(f"{target} exists and differs from the stashed version; not overwriting")

    enc = target.with_name(f".{target.name}{TMP_SUFFIXES[1]}")
    plain = target.with_name(f".{target.name}{TMP_SUFFIXES[0]}")
    try:
        _run(["rclone", "copyto", stub.remote, str(enc)])
        _decrypt(enc, plain, stub.key)
        if _hash(plain) != (stub.sha256, stub.size):
            raise KeyleftError(f"{stub_path}: decrypted content does not match the stub's hash")
        os.replace(plain, target)
    finally:
        enc.unlink(missing_ok=True)
        plain.unlink(missing_ok=True)
    return "fetched"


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
        if p.name.endswith(SUFFIX) or p.name.endswith(TMP_SUFFIXES):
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
