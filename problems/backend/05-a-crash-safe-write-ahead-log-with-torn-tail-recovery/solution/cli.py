"""CLI: append to, inspect and recover a write-ahead log.

    python -m solution.cli append --log /var/lib/app/ops.wal --kind 1 --data "user=42"
    python -m solution.cli dump   --log ops.wal --limit 5
    python -m solution.cli verify --log ops.wal          # exit 1 if the tail is damaged
    python -m solution.cli stats  --log ops.wal
    python -m solution.cli recover --log ops.wal --checkpoint ops.ckpt

``recover`` needs an application, and this CLI's demonstration application is a counter:
every record increments it and records the last payload seen. That is enough to show the
*mechanics* — replay order, skipping what a checkpoint already covered, and reporting a
torn tail instead of dying on it.

Exit codes: 0 success and a clean log, 1 the log is damaged (torn or corrupt), 2 bad input.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from solution.main import (
    CorruptLog,
    LogError,
    Wal,
    load_checkpoint,
    recover,
    scan_log,
    write_checkpoint,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wal", description="A crash-safe write-ahead log.")
    commands = parser.add_subparsers(dest="command", required=True)

    append = commands.add_parser("append", help="append one record")
    append.add_argument("--log", type=Path, required=True)
    append.add_argument("--kind", type=int, default=1)
    append.add_argument("--data", default="", help="payload as text")
    append.add_argument("--sync", choices=("record", "commit", "never"), default="record")

    dump = commands.add_parser("dump", help="print the trustworthy records as JSONL")
    dump.add_argument("--log", type=Path, required=True)
    dump.add_argument("--limit", type=int, default=0, help="stop after this many records (0 = all)")

    verify = commands.add_parser("verify", help="report whether the log is clean")
    verify.add_argument("--log", type=Path, required=True)

    stats = commands.add_parser("stats", help="count records by kind")
    stats.add_argument("--log", type=Path, required=True)

    recover_cmd = commands.add_parser("recover", help="replay the log through the demo counter")
    recover_cmd.add_argument("--log", type=Path, required=True)
    recover_cmd.add_argument("--checkpoint", type=Path, default=None)
    recover_cmd.add_argument("--write-checkpoint", type=Path, default=None,
                             help="write the resulting state here as a checkpoint")

    return parser


def demo_apply(state: object, record: object) -> dict[str, object]:
    """The toy application: count the records and remember the last payload."""
    current = state if isinstance(state, dict) else {"count": 0, "last": None, "kinds": {}}
    kinds = dict(current.get("kinds") or {})
    kinds[str(record.kind)] = kinds.get(str(record.kind), 0) + 1
    return {
        "count": int(current.get("count") or 0) + 1,
        "last": record.payload.decode("utf-8", "backslashreplace"),
        "kinds": kinds,
    }


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.command == "append":
            with Wal(args.log, sync_every=args.sync) as wal:
                seq = wal.append(args.kind, args.data.encode("utf-8"))
            print(json.dumps({"seq": seq, "log": str(args.log)}, sort_keys=True))
            return 0

        if args.command == "dump":
            scan = scan_log(args.log)
            records = scan.records if args.limit <= 0 else scan.records[:args.limit]
            for record in records:
                print(json.dumps(record.as_dict(), sort_keys=True))
            return 0 if scan.clean else 1

        if args.command == "verify":
            scan = scan_log(args.log)
            print(json.dumps(scan.as_dict(), sort_keys=True))
            return 0 if scan.clean else 1

        if args.command == "stats":
            scan = scan_log(args.log)
            counts = Counter(record.kind for record in scan.records)
            summary = {
                "records": len(scan.records),
                "by_kind": {str(kind): count for kind, count in sorted(counts.items())},
                "bytes": sum(len(record.payload) for record in scan.records),
                "last_seq": scan.last_seq,
                "clean": scan.clean,
            }
            print(json.dumps(summary, sort_keys=True))
            return 0

        if args.command == "recover":
            checkpoint = load_checkpoint(args.checkpoint) if args.checkpoint else None
            result = recover(args.log, demo_apply, checkpoint=checkpoint)
            print(
                json.dumps(
                    {
                        "state": result.state,
                        "applied": result.applied,
                        "skipped": result.skipped,
                        "next_seq": result.next_seq,
                        "clean": result.clean,
                        "tail_bytes": result.scan.tail,
                        "reason": result.scan.reason,
                    },
                    sort_keys=True,
                )
            )
            if args.write_checkpoint:
                write_checkpoint(args.write_checkpoint, result.next_seq - 1, result.state)
            return 0 if result.clean else 1
    except (LogError, CorruptLog, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"error: unknown command {args.command!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
