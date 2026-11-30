"""CLI: run one simulated transfer and print what the machinery did.

    python -m solution.cli --bytes 5000 --seed 7 --drop 0.1 --delay 5 --jitter 3
    python -m solution.cli --file payload.bin --initial-cwnd 8 --trace
    python -m solution.cli --bytes 2000 --drop 1 --max-ticks 500   # exit 1: never finished

The summary is one JSON object on stdout. ``--trace`` adds the congestion window and the
retransmission timer, one CSV row per tick, on stderr — so the summary stays pipeable.

Exit codes: 0 the payload arrived, 1 it did not (the link ate it), 2 bad input.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from solution.main import LinkConfig, TransportError, transfer


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="transport", description="A reliable transfer over a simulated link.")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--bytes", type=int, default=4000, help="size of a synthetic payload (default 4000)")
    source.add_argument("--file", type=Path, help="read the payload from this file instead")

    parser.add_argument("--seed", type=int, default=0, help="link seed; the same seed replays the same loss")
    parser.add_argument("--delay", type=int, default=10, help="one-way delay in ticks")
    parser.add_argument("--jitter", type=int, default=0, help="extra per-packet delay, 0..jitter")
    parser.add_argument("--drop", type=float, default=0.0, help="per-packet loss probability")
    parser.add_argument("--duplicate", type=float, default=0.0, help="per-packet duplication probability")
    parser.add_argument("--mss", type=int, default=100, help="payload bytes per segment")
    parser.add_argument("--rto", type=int, default=None, help="initial retransmission timeout (default: 4 RTT + 1)")
    parser.add_argument("--rwnd", type=int, default=16, help="receiver window, in segments")
    parser.add_argument("--cap", type=int, default=64, help="congestion window cap, in segments")
    parser.add_argument("--initial-cwnd", type=float, default=1.0, help="initial congestion window, in segments")
    parser.add_argument("--max-ticks", type=int, default=100_000, help="give up after this many ticks")
    parser.add_argument("--trace", action="store_true", help="write tick,cwnd,rto rows to stderr")
    return parser


def load_payload(args: argparse.Namespace) -> bytes:
    if args.file is not None:
        try:
            return args.file.read_bytes()
        except OSError as exc:
            raise TransportError(f"cannot read {args.file}: {exc.strerror}") from None
    if args.bytes < 0:
        raise TransportError(f"--bytes must be >= 0, got {args.bytes}")
    return bytes(index % 251 for index in range(args.bytes))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        payload = load_payload(args)
        result = transfer(
            payload,
            mss=args.mss,
            seed=args.seed,
            link=LinkConfig(delay=args.delay, jitter=args.jitter, drop=args.drop, duplicate=args.duplicate),
            rto=args.rto,
            cap=args.cap,
            rwnd=args.rwnd,
            initial_cwnd=args.initial_cwnd,
            max_ticks=args.max_ticks,
            trace=args.trace,
        )
    except TransportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    summary = {
        "completed": result.completed,
        "bytes_sent": len(payload),
        "bytes_delivered": len(result.payload),
        "intact": result.payload == payload,
        "ticks": result.ticks,
        "segments": result.segments,
        "retransmissions": result.retransmissions,
        "timeouts": result.timeouts,
        "fast_retransmits": result.fast_retransmits,
        "duplicate_acks": result.duplicate_acks,
        "dropped_by_link": result.dropped,
        "duplicated_by_link": result.duplicated,
        "throughput": round(result.throughput, 4),
    }
    print(json.dumps(summary, sort_keys=True))

    if args.trace:
        print("tick,cwnd,rto", file=sys.stderr)
        for tick, (cwnd, rto) in enumerate(zip(result.cwnd_trace, result.rto_trace)):
            print(f"{tick},{cwnd:g},{rto}", file=sys.stderr)

    return 0 if result.completed else 1


if __name__ == "__main__":
    raise SystemExit(main())
