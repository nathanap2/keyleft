import argparse
import os
import sys
from pathlib import Path

from .core import KeyleftError, fetch, files_to_stash, stash, stubs_to_fetch


def _default_staging() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(cache) / "keyleft"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="keyleft",
        description="Replace files by small key stubs; their encrypted content goes to an rclone remote.",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("paths", nargs="+", type=Path)
    common.add_argument("--batch-mb", type=float, default=512,
                        help="max size of a batch moved in one rclone call (default: 512)")
    common.add_argument("--staging-dir", type=Path, default=_default_staging(),
                        help="where batches are prepared (default: ~/.cache/keyleft)")
    common.add_argument("--max-batches", type=int, default=None,
                        help="stop after this many batches (run again to continue)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_stash = sub.add_parser("stash", parents=[common],
                             help="encrypt and upload files, replace each by a .keyleft stub")
    p_stash.add_argument("--remote", default=os.environ.get("KEYLEFT_REMOTE"),
                         help="rclone destination, e.g. gdrive:keyleft (default: $KEYLEFT_REMOTE)")
    sub.add_parser("fetch", parents=[common],
                   help="download and decrypt the files behind .keyleft stubs")

    args = parser.parse_args(argv)
    batch_bytes = int(args.batch_mb * 2**20)
    report = lambda msg: print(msg, flush=True)
    try:
        if args.command == "stash":
            if not args.remote:
                parser.error("no remote given: use --remote or set KEYLEFT_REMOTE")
            stash(files_to_stash(args.paths), args.remote, args.staging_dir, batch_bytes, args.max_batches, report)
        else:
            fetch(stubs_to_fetch(args.paths), args.staging_dir, batch_bytes, args.max_batches, report)
    except KeyleftError as e:
        print(f"keyleft: error: {e}", file=sys.stderr)
        return 1
    return 0
