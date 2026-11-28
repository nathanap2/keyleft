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

## Requirements

- Python ≥ 3.11
- [rclone](https://rclone.org/install/), with a configured remote (`rclone config`)
- [gpg](https://gnupg.org/)

## Install

```bash
uv tool install git+https://github.com/<you>/keyleft   # or: pipx install ...
```

## Usage

```bash
export KEYLEFT_REMOTE=gdrive:keyleft    # where encrypted objects go (or pass --remote)

keyleft stash ~/books            # every file → encrypted upload + stub, local copy deleted
keyleft fetch ~/books/physics    # stubs → original files again (stubs are kept)
keyleft stash ~/books            # unchanged fetched files: local copy dropped, no re-upload
                                 # modified ones: re-uploaded, old remote object deleted
```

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
- Commands stop at the first error; re-running them resumes where they stopped.

## Caveats

- The stub stores the remote by its rclone name (`gdrive:`): renaming the remote in your
  rclone config breaks existing stubs.
- Deleting a stub leaves its encrypted object orphaned on the remote.

## License

MIT
