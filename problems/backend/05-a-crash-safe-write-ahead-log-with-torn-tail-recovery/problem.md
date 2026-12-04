---
title: A crash-safe write-ahead log with torn-tail recovery
category: backend
level: hard
concepts: write-ahead log, CRC32, torn writes, crash recovery, checkpoints, group commit
status: solved
---

# A crash-safe write-ahead log with torn-tail recovery

## Context

The service wrote a small JSON document per request into an append-only file, then
`json.dump` into the database a minute later. One Tuesday the node was killed mid-write.
On restart the loader did what loaders do — `for line in f: json.loads(line)` — and died on
the last line with `Expecting value: line 48211`. An operator deleted "the broken line".
The next restart died on the line before it, because the kill had landed in the middle of
a **two-line** record.

Nothing in that story is exotic: a process killed between two `write` calls leaves a
partial record, and a format without a length and a checksum cannot tell a partial record
from a complete one. Every database solves this with a log that is boring on purpose:

- **length-prefixed records**, so a reader knows how much data it needs *before* allocating;
- **a checksum per record**, so a payload that changed after it was written is detectable;
- **a scan that is a prefix**, not a set: stop at the first record you cannot trust,
  because everything after it may be garbage;
- **a sequence number**, so a writer that restarts knows where to continue and a replay
  knows what it has already applied.

This problem asks for exactly that, plus the two things that make it usable in a real
service: a **durability policy** that distinguishes "written" from "fsynced" (group
commit), and a **checkpoint** so replay does not have to start at the beginning of time.

## Input / Output

```
input  -> a log file, a writer with a sync policy, an application callback
output -> records (seq, kind, payload), a scan report, a recovery result
```

The record layout, chosen so `xxd` can read it:

```
<seq: u64 LE><kind: u8><length: u32 LE><payload: length bytes><crc32: u32 LE>
 └──────────────── 13 bytes ─────────────────┘                    └─ over header+payload ─┘
```

The CLI:

```console
$ python -m solution.cli append --log ops.wal --kind 1 --data "user=42"
{"log": "ops.wal", "seq": 1}

$ python -m solution.cli verify --log ops.wal
{"detail": "", "last_seq": 1, "records": 1, "reason": null, "tail_bytes": 0, "valid_bytes": 19}

$ truncate -s -4 ops.wal && python -m solution.cli verify --log ops.wal ; echo "exit: $?"
{"detail": "record at 0 needs 19 bytes, 15 available", "last_seq": 0, "records": 0,
 "reason": "torn", "tail_bytes": 15, "valid_bytes": 0}
exit: 1
```

## Requirements

| # | Requirement | Why it matters |
|---|-------------|----------------|
| 1 | A record is `header(13) + payload + crc32(4)`, little-endian, with the CRC covering the header and the payload. | A checksum over the payload alone lets a corrupted *length* silently re-frame the rest of the file. |
| 2 | Decoding distinguishes **torn** (bytes ended early) from **corrupt** (complete, but the CRC does not match). | A torn tail is a crash and is routine; a CRC mismatch inside a complete record means the bytes changed afterwards, which is an incident. |
| 3 | `scan` returns the valid prefix, the byte offset where it stopped, the remaining tail and the reason. | Recovery needs to know *where* the damage starts, not merely that there is some. |
| 4 | Scanning a truncated log at **every** byte offset returns exactly the records that fit — no invented record, no exception. | This is the property the whole format exists for, and it is cheap to test exhaustively. |
| 5 | A length field above a sanity limit (64 MiB) is treated as corruption, before any allocation. | `length = 0xFFFFFFFF` must not become a 4 GB allocation. |
| 6 | Opening a log for writing **reconciles** it: a torn tail is truncated away and `repaired_bytes` reports how much was cut. | Appending after a torn record hides the new data behind the ruin of the old one. |
| 7 | The writer continues from `last_valid_seq + 1`, never from 1 and never from the torn record's number. | Duplicate sequence numbers turn a replay into a double-apply. |
| 8 | `sync_every` is explicit: `record` (fsync each append), `commit` (fsync on `commit()`, group commit), `never` (OS decides). | "Durable" and "written" are different promises, and a service must choose deliberately. |
| 9 | `append_many` writes a batch and syncs once. | Group commit is the difference between 200 and 20,000 durable writes per second. |
| 10 | Reopening a closed log or using a closed writer raises a clear error rather than writing to a closed handle. | A `ValueError` from deep inside `io` is not a diagnosis. |
| 11 | Checkpoints are written atomically (`tmp` + `fsync` + `os.replace`) and carry a version. | A torn checkpoint is worse than no checkpoint: it replays from a state that never existed. |
| 12 | A checkpoint from a newer version is refused, not guessed at. | Silently misreading state loses data quietly, which is the worst outcome available. |
| 13 | Recovery replays records **after** the checkpoint's sequence, and reports `applied` and `skipped`. | The point of a checkpoint is that replay gets shorter, and a number proves it did. |
| 14 | A torn tail during recovery is reported (`clean == False`) while still applying everything before it. | Refusing to start because of a crash is not recovery. |
| 15 | 81 unit tests and 13 doctests pass, including a truncation sweep over every byte offset of a five-record log. | The format's guarantee is exhaustive, so the test is too. |

## Constraints & acceptance criteria

- Standard library only (`struct`, `zlib`, `json`, `os`); no database, no `mkstemp` cleverness.
- Recovery must never raise on a torn log; it must return a result whose `clean` is `False`
  and whose records stop at the damage.
- The CRC must be computed over header **and** payload, so a single flipped byte anywhere in
  the record is caught (the tests flip one in the header, one in the payload, one in the CRC).
- Checkpoint writes must leave no temporary file behind and must survive being overwritten.
- The truncation sweep must pass for every offset from 0 to the full length.

## Assumptions (write them down — real problems are under-specified)

- The application's semantics live in `apply(state, record) -> state`; the log promises only
  order, exactly-once-per-record, and never a torn one.
- `os.replace` is atomic within a filesystem; checkpoint and log live on the same one. Across
  filesystems you need a different protocol, and saying so is part of the design.
- A CRC32 detects accident, not tampering. An attacker who can rewrite the file can rewrite
  the CRC too; this is a corruption-detection format, not a signature.
- Sequence numbers are 64-bit and assigned by one writer. Two writers on one log is a
  different problem (that is what leases and fencing tokens are for).
- A torn record is truncated on open. If you would rather keep it for forensics, copy the
  file before the writer touches it — the log's job is to serve the next restart.

## How to run

```bash
cd problems/backend/05-a-crash-safe-write-ahead-log-with-torn-tail-recovery
python -m unittest discover -s tests -t .

python -m solution.cli append --log /tmp/ops.wal --data "a"
python -m solution.cli append --log /tmp/ops.wal --data "b"
python -m solution.cli dump   --log /tmp/ops.wal
python - <<'PY'
from pathlib import Path
path = Path("/tmp/ops.wal")
path.write_bytes(path.read_bytes()[:-3])      # the crash
PY
python -m solution.cli verify --log /tmp/ops.wal ; echo "exit: $?"
python -m solution.cli recover --log /tmp/ops.wal
```

`verify` exits 1 after the truncation and `recover` still returns the first record — the
whole point of the format in two commands.

## Stretch goals

- **Segmented logs**: rotate at a size limit and delete segments a checkpoint has made
  redundant, which is what turns a log into a storage engine.
- **Checksums with recovery**: store a CRC32C per 4 KiB block as well, so a single bad block
  loses 4 KiB and not the rest of the file.
- **Two-phase commit**: log a prepared record, then a commit record, and make recovery honour
  the difference — the smallest honest transactional protocol.
- **Concurrent writers**: one writer with an `flock` and a "log poisoned" marker when the
  lock is lost, which is the fencing problem in a different costume.
- **Benchmark mode**: measure group commit at batch sizes 1, 10 and 100, and show the
  fsync-per-record cliff with real numbers instead of an assertion.
