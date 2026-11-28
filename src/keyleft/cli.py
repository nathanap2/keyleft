import argparse
import os
import sys
from pathlib import Path

from .core import KeyleftError, fetch_stub, files_to_stash, stash_file, stubs_to_fetch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="keyleft",
        description="Replace files by small key stubs; their encrypted content goes to an rclone remote.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_stash = sub.add_parser("stash", help="encrypt and upload files, replace each by a .keyleft stub")
    p_stash.add_argument("paths", nargs="+", type=Path)
    p_stash.add_argument("--remote", default=os.environ.get("KEYLEFT_REMOTE"),
                         help="rclone destination, e.g. gdrive:keyleft (default: $KEYLEFT_REMOTE)")

    p_fetch = sub.add_parser("fetch", help="download and decrypt the files behind .keyleft stubs")
    p_fetch.add_argument("paths", nargs="+", type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == "stash":
            if not args.remote:
                parser.error("no remote given: use --remote or set KEYLEFT_REMOTE")
            items = files_to_stash(args.paths)
            action = lambda p: stash_file(p, args.remote)
        else:
            items = stubs_to_fetch(args.paths)
            action = fetch_stub
        for i, item in enumerate(items, 1):
            print(f"[{i}/{len(items)}] {item}: {action(item)}", flush=True)
    except KeyleftError as e:
        print(f"keyleft: error: {e}", file=sys.stderr)
        return 1
    return 0
