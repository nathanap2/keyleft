# keyleft

Keep your folder tree, lose the bulk. `keyleft` replaces each file with a tiny
**stub** (`book.pdf` → `book.pdf.keyleft`) and stores the file's encrypted content on any
[rclone](https://rclone.org) remote (Google Drive, Dropbox, S3, SFTP, …).

- **One random key per file, kept in its stub.** No master password, nothing to type,
  nothing hidden in a config file. The stub *is* the file, as far as you are concerned:
  move it, rename it, sort it into folders; losing it is like losing the file.
- **The remote sees nothing**: objects have random names and are encrypted with
  AES-256 (gpg).
- **No lock-in**: every stub contains the plain `rclone` + `gpg` command that restores
  it without keyleft.

## Why

You have cheap cloud storage, but you don't want to hand it your files in clear. The
existing tools all solve a slightly different problem:

| Tool | What it does | Why it's not this |
|---|---|---|
| [rclone crypt](https://rclone.org/crypt/), [Cryptomator](https://cryptomator.org/), gocryptfs | An encrypted mirror of a folder, unlocked by one master key | Your files now live *over there*, behind a mount or a sync. Locally you keep a config file with a master key, not your folder. |
| [restic](https://restic.net/), [Kopia](https://kopia.io/), Borg | Encrypted, deduplicated backups | Built for snapshots and restores, not for browsing and reorganising what you stored. |
| [git-annex](https://git-annex.branchable.com/) | Replaces files with symlinks, content stored elsewhere (optionally encrypted) | Closest in spirit, but requires a git repository, one key for the whole repository, and a lot of machinery. |

keyleft's idea is simpler: **a file becomes a key**. Locally you keep your tree exactly as
it was, except that each file is replaced by a few hundred bytes holding the location of its
encrypted copy and the key that opens it. You keep organising your library by moving stubs
around; the bulk lives in the cloud, unreadable to whoever hosts it.

## Requirements

- Python ≥ 3.11
- [rclone](https://rclone.org/install/), with a configured remote (`rclone config`)
- [gpg](https://gnupg.org/)

## Install

```bash
uv tool install git+https://github.com/nathanap2/keyleft   # or: pipx install git+https://...
```

## Usage

```bash
export KEYLEFT_REMOTE=gdrive:keyleft    # where encrypted objects go (or pass --remote)

keyleft stash ~/books            # every file → encrypted upload + stub, local copy deleted
keyleft fetch ~/books/physics    # stubs → original files again (stubs are kept)
keyleft stash ~/books            # unchanged fetched files: local copy dropped, no re-upload
                                 # modified ones: re-uploaded, old remote object deleted
```

Files are encrypted into a staging directory (`~/.cache/keyleft`, `--staging-dir`) and
transferred in batches (`--batch-mb`, default 512) with a single rclone call each, because
every rclone call costs seconds of connection setup on cloud remotes. `--max-batches N` stops
after N batches, to progress step by step on a slow connection. Standard `RCLONE_*`
environment variables apply (e.g. `RCLONE_TRANSFERS=8`).

A stub looks like this:

```toml
# keyleft stub: the original file is stored encrypted at the remote below.
# Keep this file safe: it holds the only copy of the decryption key.
# Restore with keyleft:  keyleft fetch <this file>
# Restore by hand:       rclone cat gdrive:keyleft/3f2a….gpg | gpg --batch --pinentry-mode loopback --passphrase … --decrypt > FILE
version = 1
remote = "gdrive:keyleft/3f2a….gpg"
key = "…"
sha256 = "…"
size = 1048576
encrypted_size = 1031207
```

## Guarantees

- A local file is deleted only after its encrypted copy is uploaded, its size checked
  on the remote, and its stub written to disk.
- `fetch` checks the SHA-256 of the decrypted content before putting the file in place,
  and never overwrites a local file that differs from the stashed version.
- Commands stop at the first error; re-running them resumes where they stopped. An
  interrupted batch may leave already-uploaded objects without stubs (orphans on the
  remote), never a deleted file without its stub.

## Caveats

- The stub stores the remote by its rclone name (`gdrive:`): renaming the remote in your
  rclone config breaks existing stubs.
- Deleting a stub leaves its encrypted object orphaned on the remote.

## License

MIT
