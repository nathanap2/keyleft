"""End-to-end tests: they drive the real CLI with real gpg and rclone, using a local
directory as the remote."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def env(tmp_path):
    gnupg = tmp_path / "gnupg"
    gnupg.mkdir(mode=0o700)
    yield {**os.environ, "GNUPGHOME": str(gnupg), "RCLONE_CONFIG": str(tmp_path / "rclone.conf"),
            "KEYLEFT_REMOTE": str(tmp_path / "remote"), "XDG_CACHE_HOME": str(tmp_path / "cache")}
    # gpg starts an agent for each GNUPGHOME; don't leave one running per test.
    subprocess.run(["gpgconf", "--homedir", str(gnupg), "--kill", "gpg-agent"], check=True)


@pytest.fixture
def keyleft(env):
    def run(*args, ok=True, extra_env=None):
        proc = subprocess.run([sys.executable, "-m", "keyleft", *map(str, args)],
                              env={**env, **(extra_env or {})}, capture_output=True, text=True)
        assert (proc.returncode == 0) == ok, proc.stdout + proc.stderr
        # Whatever happened, no encrypted or plain copy is left behind in the staging area.
        staging = Path(env["XDG_CACHE_HOME"]) / "keyleft"
        assert not [p for p in staging.rglob("*") if p.is_file()]
        return proc
    return run


def tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def remote_objects(env) -> list[Path]:
    remote = Path(env["KEYLEFT_REMOTE"])
    return sorted(p for p in remote.rglob("*") if p.is_file()) if remote.exists() else []


def test_stash_reorganize_fetch_round_trip(tmp_path, env, keyleft):
    lib = tmp_path / "library"
    originals = {
        "sciences/Feynman.pdf": os.urandom(300_000),
        "sciences/physique/été à Paris.epub": os.urandom(5_000),
        "essais/notes.txt": b"some plain text that should never appear remotely " * 50,
        "empty.txt": b"",
    }
    for rel, data in originals.items():
        (lib / rel).parent.mkdir(parents=True, exist_ok=True)
        (lib / rel).write_bytes(data)

    # Small batches: several rclone calls. Stop after the first one, then resume.
    keyleft("stash", lib, "--batch-mb", 0.1, "--max-batches", 1)
    partial = tree(lib)
    assert 0 < sum(rel.endswith(".keyleft") for rel in partial) < len(originals)
    assert len(partial) == len(originals)  # each file is either still there or a stub
    keyleft("stash", lib, "--batch-mb", 0.1)

    # Locally only stubs remain, one per original, in the same places.
    assert sorted(tree(lib)) == sorted(rel + ".keyleft" for rel in originals)
    # Remotely, nothing reveals names or content.
    objects = remote_objects(env)
    assert len(objects) == len(originals)
    for obj in objects:
        blob = obj.read_bytes()
        assert not any(Path(rel).stem in obj.name for rel in originals)
        assert not any(len(d) >= 64 and d[:64] in blob for d in originals.values())

    # Stubs can be moved and renamed like ordinary files.
    (lib / "rangés").mkdir()
    (lib / "sciences/Feynman.pdf.keyleft").rename(lib / "rangés/Lectures.pdf.keyleft")

    keyleft("fetch", lib, "--batch-mb", 0.1)

    restored = {rel: data for rel, data in tree(lib).items() if not rel.endswith(".keyleft")}
    expected = dict(originals)
    expected["rangés/Lectures.pdf"] = expected.pop("sciences/Feynman.pdf")
    assert restored == expected


def test_stub_alone_is_enough_to_recover_by_hand(tmp_path, env, keyleft):
    f = tmp_path / "book.pdf"
    data = os.urandom(50_000)
    f.write_bytes(data)
    keyleft("stash", f)

    stub_text = (tmp_path / "book.pdf.keyleft").read_text()
    command = re.search(r"^# Restore by hand:\s+(.*)$", stub_text, re.M).group(1)
    out = tmp_path / "recovered.pdf"
    subprocess.run(command.replace("> FILE", f"> '{out}'"), shell=True, env=env, check=True,
                   capture_output=True)
    assert out.read_bytes() == data


def test_restash_reuses_unchanged_upload_and_replaces_changed_one(tmp_path, env, keyleft):
    f = tmp_path / "doc.txt"
    f.write_bytes(b"version 1")
    keyleft("stash", f)
    [first] = remote_objects(env)

    keyleft("fetch", tmp_path / "doc.txt.keyleft")
    assert f.read_bytes() == b"version 1"
    keyleft("stash", f)  # unchanged: no new upload, local copy dropped
    assert remote_objects(env) == [first] and not f.exists()

    keyleft("fetch", tmp_path / "doc.txt.keyleft")
    f.write_bytes(b"version 2")
    keyleft("stash", f)  # changed: new upload replaces the old one
    [second] = remote_objects(env)
    assert second != first

    keyleft("fetch", tmp_path)
    assert f.read_bytes() == b"version 2"


def test_fetch_fails_loudly_and_never_clobbers(tmp_path, env, keyleft):
    a, b = tmp_path / "a.bin", tmp_path / "b.bin"
    a.write_bytes(os.urandom(10_000))
    b.write_bytes(os.urandom(10_000))
    keyleft("stash", a, b)

    # A local file that differs from the stashed version is never overwritten.
    a.write_bytes(b"something else")
    assert "differs" in keyleft("fetch", tmp_path / "a.bin.keyleft", ok=False).stderr
    assert a.read_bytes() == b"something else"

    # A tampered remote copy is rejected and nothing is written.
    for obj in remote_objects(env):
        blob = bytearray(obj.read_bytes())
        blob[len(blob) // 2] ^= 0xFF
        obj.write_bytes(bytes(blob))
    keyleft("fetch", tmp_path / "b.bin.keyleft", ok=False)
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == [
        "a.bin", "a.bin.keyleft", "b.bin.keyleft"]


def test_interrupted_upload_resumes_without_resending_or_orphans(tmp_path, env, keyleft):
    lib = tmp_path / "library"
    lib.mkdir()
    originals = {f"book{i}.pdf": os.urandom(100_000) for i in range(3)}
    for name, data in originals.items():
        (lib / name).write_bytes(data)

    # rclone gives up after ~2 of the 3 files: a connection lost in the middle of a batch.
    cut = {"RCLONE_MAX_TRANSFER": "250k", "RCLONE_CUTOFF_MODE": "cautious", "RCLONE_TRANSFERS": "1"}
    keyleft("stash", lib, extra_env=cut, ok=False)
    sent = remote_objects(env)
    assert len(sent) == 2
    assert all((lib / name).read_bytes() == data for name, data in originals.items())

    keyleft("stash", lib)
    objects = remote_objects(env)
    assert len(objects) == 3 and set(sent) <= set(objects)  # what was sent is kept, no orphan
    assert sorted(tree(lib)) == sorted(name + ".keyleft" for name in originals)

    keyleft("fetch", lib)
    assert {k: v for k, v in tree(lib).items() if not k.endswith(".keyleft")} == originals
