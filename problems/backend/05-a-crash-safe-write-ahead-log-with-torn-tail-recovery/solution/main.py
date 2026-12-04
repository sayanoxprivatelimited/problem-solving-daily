r"""A write-ahead log that survives the machine dying in the middle of a write.

Every database you have used writes a log before it writes the data, and the reason is
one sentence long: a crash can tear the file. The process is killed between two ``write``
calls, or the page cache is flushed in pieces, and the last record on disk is **half a
record** — a valid-looking header claiming 900 bytes of payload, followed by 40.

That is the case this module exists for. The rules it implements:

* **One record, one checksum.** A record is a header (sequence, kind, length), its
  payload, and a CRC32 over both. A record that is missing bytes or whose CRC does not
  match is not a record.
* **Scanning is a prefix, not a set.** Recovery reads records in order and stops at the
  first one it cannot trust. Everything before it is data; everything from it on is the
  crash.
* **Torn is normal, corrupt is suspicious.** A short tail is what a crash looks like, so
  it is reported as ``torn`` and never raises. A checksum mismatch *inside* a complete
  record is different — it means the bytes changed after they were written, and that is
  reported as ``corrupt`` so a caller can decide to page someone.
* **Sequence numbers make replay idempotent.** A log reopened after a crash continues
  from the last valid sequence, and a replay from a checkpoint skips anything it has
  already applied.

The record layout is deliberately boring, because a log you cannot read with ``xxd`` is a
log you cannot debug at 3 a.m.::

    <seq: 8 bytes little-endian><kind: 1 byte><length: 4 bytes><payload: length bytes>
    <crc32 of the 13-byte header and the payload: 4 bytes>

    >>> blob = encode(1, 7, b"hello")
    >>> len(blob), blob[:13].hex()
    (22, '01000000000000000705000000')

    >>> decode(blob)
    Record(seq=1, kind=7, payload=b'hello')

A torn tail is reported, never raised:

    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     path = Path(tmp) / "log.wal"
    ...     with open(path, "wb") as fh:
    ...         _ = fh.write(encode(1, 1, b"a") + encode(2, 1, b"b") + encode(3, 1, b"cc")[:9])
    ...     scan = scan_log(path)
    >>> [record.seq for record in scan.records], scan.tail, scan.reason
    ([1, 2], 9, 'torn')

The same log, reopened by a writer, continues at the right sequence — not at 1, and not at
the torn record's number:

    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     path = Path(tmp) / "log.wal"
    ...     with open(path, "wb") as fh:
    ...         _ = fh.write(encode(1, 1, b"a") + encode(2, 1, b"b")[:10])
    ...     with Wal(path) as wal:
    ...         next_seq = wal.append(1, b"c")
    >>> next_seq
    2
"""
from __future__ import annotations

import json
import os
import struct
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence

__all__ = [
    "CHECKPOINT_VERSION",
    "HEADER",
    "MAX_PAYLOAD",
    "RECORD_OVERHEAD",
    "Checkpoint",
    "CorruptLog",
    "LogError",
    "Record",
    "RecoveryResult",
    "ScanResult",
    "TornRecord",
    "Wal",
    "decode",
    "encode",
    "load_checkpoint",
    "recover",
    "flip_byte",
    "iter_records",
    "peek_length",
    "replay_into",
    "scan_bytes",
    "scan_log",
    "truncate_to",
    "write_checkpoint",
]

#: ``<seq: u64><kind: u8><length: u32>`` — little-endian, no padding.
HEADER = struct.Struct("<QBI")
TRAILER = struct.Struct("<I")
RECORD_OVERHEAD = HEADER.size + TRAILER.size

#: A four-gigabyte record is a corrupt length field, not a big write.
MAX_PAYLOAD = 64 * 1024 * 1024

#: Bumped when the on-disk shape of a checkpoint changes.
CHECKPOINT_VERSION = 1

#: The CRC is computed over the header and the payload, so a truncated payload fails too.
_CRC_PREFIX = HEADER.size


class LogError(Exception):
    """Base class for every failure this module raises deliberately."""


class TornRecord(LogError):
    """The bytes end in the middle of a record: a crash, not a bug."""


class CorruptLog(LogError):
    """A complete record failed its checksum: the bytes changed after they were written."""


@dataclass(frozen=True, slots=True)
class Record:
    """One logged operation: a sequence number, an application-defined kind, a payload."""

    seq: int
    kind: int
    payload: bytes

    def as_dict(self) -> dict[str, object]:
        """The JSON shape the CLI prints — payloads are escaped, never assumed to be text."""
        return {
            "seq": self.seq,
            "kind": self.kind,
            "length": len(self.payload),
            "payload": self.payload.decode("utf-8", "backslashreplace"),
        }


@dataclass(frozen=True, slots=True)
class ScanResult:
    """What a read of the log found before it had to stop."""

    records: tuple[Record, ...]
    valid_bytes: int
    tail: int
    reason: str | None = None
    detail: str = ""

    @property
    def clean(self) -> bool:
        return self.reason is None

    @property
    def last_seq(self) -> int:
        return self.records[-1].seq if self.records else 0

    @property
    def next_seq(self) -> int:
        """Where a writer should continue: one past the last record it can trust."""
        return self.last_seq + 1

    def as_dict(self) -> dict[str, object]:
        return {
            "records": len(self.records),
            "last_seq": self.last_seq,
            "valid_bytes": self.valid_bytes,
            "tail_bytes": self.tail,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class RecoveryResult:
    """The outcome of replaying a log (optionally from a checkpoint) into state."""

    state: object
    applied: int
    skipped: int
    scan: ScanResult
    next_seq: int

    @property
    def clean(self) -> bool:
        return self.scan.clean


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """A snapshot of the state as of ``seq`` — everything up to and including it is done."""

    seq: int
    state: object
    version: int = CHECKPOINT_VERSION


def _crc(header: bytes, payload: bytes) -> int:
    return zlib.crc32(header + payload) & 0xFFFFFFFF


def encode(seq: int, kind: int, payload: bytes = b"") -> bytes:
    """Serialize one record. The inverse of :func:`decode` for every well-formed input.

    >>> len(encode(1, 0, b"")), len(encode(2, 255, b"abc"))
    (17, 20)
    """
    if not 0 <= seq < 2**64:
        raise LogError(f"seq must fit in 64 bits, got {seq}")
    if not 0 <= kind <= 0xFF:
        raise LogError(f"kind must fit in one byte, got {kind}")
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise LogError(f"payload must be bytes, got {type(payload).__name__}")
    payload = bytes(payload)
    if len(payload) > MAX_PAYLOAD:
        raise LogError(f"payload of {len(payload)} bytes exceeds the {MAX_PAYLOAD}-byte limit")

    header = HEADER.pack(seq, kind, len(payload))
    return header + payload + TRAILER.pack(_crc(header, payload))


def peek_length(blob: bytes, offset: int = 0) -> int:
    """Total bytes the record at ``offset`` claims, or raise if the header is incomplete.

    Used by the scanner to decide "is there enough data?" before allocating anything.

    >>> peek_length(encode(1, 0, b"abc"))
    20
    """
    if offset + HEADER.size > len(blob):
        raise TornRecord(f"incomplete header at {offset}")
    _, _, length = HEADER.unpack_from(blob, offset)
    if length > MAX_PAYLOAD:
        raise CorruptLog(f"length {length} at {offset} exceeds the {MAX_PAYLOAD}-byte limit")
    return HEADER.size + length + TRAILER.size


def decode(blob: bytes, offset: int = 0) -> Record:
    """Parse exactly one record at ``offset``.

    Raises :class:`TornRecord` if the bytes end early and :class:`CorruptLog` if the
    checksum does not match — the distinction a recovery routine needs.
    """
    seq, kind, length = HEADER.unpack_from(blob, offset) if offset + HEADER.size <= len(blob) else _short(offset)
    total = HEADER.size + length + TRAILER.size
    if length > MAX_PAYLOAD:
        raise CorruptLog(f"length {length} at {offset} exceeds the {MAX_PAYLOAD}-byte limit")
    if offset + total > len(blob):
        raise TornRecord(f"record at {offset} needs {total} bytes, {len(blob) - offset} available")

    header = bytes(blob[offset:offset + HEADER.size])
    payload = bytes(blob[offset + HEADER.size:offset + HEADER.size + length])
    (stored,) = TRAILER.unpack_from(blob, offset + HEADER.size + length)
    actual = _crc(header, payload)
    if stored != actual:
        raise CorruptLog(f"crc mismatch at {offset}: stored {stored:08x}, computed {actual:08x}")
    return Record(seq=seq, kind=kind, payload=payload)


def _short(offset: int) -> tuple[int, int, int]:
    raise TornRecord(f"incomplete header at {offset}")


def scan_bytes(blob: bytes) -> ScanResult:
    """Read a whole log from memory, stopping at the first record that cannot be trusted."""
    records: list[Record] = []
    offset = 0
    while offset < len(blob):
        try:
            record = decode(blob, offset)
        except TornRecord as exc:
            return ScanResult(tuple(records), offset, len(blob) - offset, "torn", str(exc))
        except CorruptLog as exc:
            return ScanResult(tuple(records), offset, len(blob) - offset, "corrupt", str(exc))
        records.append(record)
        offset += RECORD_OVERHEAD + len(record.payload)
    return ScanResult(tuple(records), offset, 0, None, "")


def scan_log(path: str | os.PathLike[str]) -> ScanResult:
    """Read a log from disk. A missing file is an empty, clean log, not an error.

    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     scan_log(Path(tmp) / "absent.wal").clean
    True
    """
    path = Path(path)
    try:
        blob = path.read_bytes()
    except FileNotFoundError:
        return ScanResult((), 0, 0, None, "")
    return scan_bytes(blob)


def iter_records(path: str | os.PathLike[str]) -> Iterator[Record]:
    """Every trustworthy record, in order — the streaming form of :func:`scan_log`."""
    yield from scan_log(path).records


class Wal:
    """An append-only log with a sequence counter and an explicit durability policy.

    ``sync_every="record"`` fsyncs after every append (slow, safest), ``"commit"`` fsyncs
    only when :meth:`commit` is called (group commit — the normal choice), and ``"never"``
    leaves it to the operating system (fast, and fine for a cache you can rebuild).

    Opening a log **reconciles it with reality**: a torn tail is truncated away, so the
    next append cannot be welded onto half a record and become invisible to every later
    recovery.
    """

    __slots__ = ("path", "sync_every", "_handle", "_seq", "_closed", "_repairs")

    def __init__(self, path: str | os.PathLike[str], *, sync_every: str = "commit") -> None:
        if sync_every not in ("record", "commit", "never"):
            raise LogError(f"sync_every must be record, commit or never, got {sync_every!r}")
        self.path = Path(path)
        self.sync_every = sync_every
        self.path.parent.mkdir(parents=True, exist_ok=True)

        scan = scan_log(self.path)
        self._seq = scan.next_seq
        self._repairs = scan.tail
        self._closed = False
        # ``r+b`` then seek to the valid prefix: appending after a torn record would hide
        # the new data behind the ruin of the old one.
        handle = open(self.path, "a+b")
        handle.seek(0)
        if scan.tail:
            handle.truncate(scan.valid_bytes)
        handle.seek(0, os.SEEK_END)
        self._handle = handle

    # ------------------------------------------------------------------ properties

    @property
    def next_seq(self) -> int:
        return self._seq

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def repaired_bytes(self) -> int:
        """How much torn tail this writer cut off when it opened the log."""
        return self._repairs

    # ------------------------------------------------------------------ writing

    def append(self, kind: int, payload: bytes = b"") -> int:
        """Append one record and return its sequence number."""
        return self.append_many([(kind, payload)])[0]

    def append_many(self, entries: Sequence[tuple[int, bytes]]) -> list[int]:
        """Append several records, then (maybe) sync once — the point of group commit."""
        if self._closed:
            raise LogError("the log is closed")
        blob = bytearray()
        seqs: list[int] = []
        for kind, payload in entries:
            blob += encode(self._seq, kind, payload)
            seqs.append(self._seq)
            self._seq += 1
        if not blob:
            return []

        self._handle.write(bytes(blob))
        if self.sync_every == "record":
            self.commit()
        return seqs

    def commit(self) -> None:
        """Flush the buffer and fsync — the durability boundary, not the write boundary."""
        if self._closed:
            raise LogError("the log is closed")
        self._handle.flush()
        os.fsync(self._handle.fileno())

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.commit()
        finally:
            self._handle.close()
            self._closed = True

    def __enter__(self) -> "Wal":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Wal({str(self.path)!r}, next_seq={self._seq}, sync_every={self.sync_every!r})"


def write_checkpoint(path: str | os.PathLike[str], seq: int, state: object) -> None:
    """Write a checkpoint atomically: a torn checkpoint must never be readable.

    The state is JSON-serialisable by contract, and the file is replaced with
    :func:`os.replace`, which is atomic within a filesystem: a reader sees the old
    checkpoint or the new one, never half of either.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"version": CHECKPOINT_VERSION, "seq": seq, "state": state}, sort_keys=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def load_checkpoint(path: str | os.PathLike[str]) -> Checkpoint | None:
    """Read a checkpoint, or ``None`` when there is not one yet.

    A checkpoint written by a newer version is refused rather than guessed at: replaying
    an unknown state shape silently loses data.
    """
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        document = json.loads(raw)
        version = int(document["version"])
        seq = int(document["seq"])
        state = document["state"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CorruptLog(f"checkpoint {path} is unreadable: {exc}") from None
    if version > CHECKPOINT_VERSION:
        raise CorruptLog(f"checkpoint {path} has version {version}, newer than {CHECKPOINT_VERSION}")
    return Checkpoint(seq=seq, state=state, version=version)


def recover(
    path: str | os.PathLike[str],
    apply: Callable[[object, Record], object],
    *,
    checkpoint: Checkpoint | None = None,
    initial: object = None,
) -> RecoveryResult:
    """Replay the log through ``apply``, starting from a checkpoint when there is one.

    ``apply(state, record) -> state`` is where the application's semantics live; the log
    only guarantees that it sees each record once, in sequence order, and never a torn one.

    >>> def apply(state, record):
    ...     state = dict(state or {})
    ...     state[record.payload] = record.seq
    ...     return state
    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     path = Path(tmp) / "log.wal"
    ...     with Wal(path) as wal:
    ...         _ = wal.append(1, b"a")
    ...         _ = wal.append(1, b"b")
    ...     result = recover(path, apply)
    >>> result.state, result.applied, result.next_seq, result.clean
    ({b'a': 1, b'b': 2}, 2, 3, True)
    """
    scan = scan_log(path)
    state = initial if checkpoint is None else checkpoint.state
    floor = -1 if checkpoint is None else checkpoint.seq

    applied = 0
    skipped = 0
    for record in scan.records:
        if record.seq <= floor:
            skipped += 1  # already folded into the checkpoint
            continue
        state = apply(state, record)
        applied += 1
    return RecoveryResult(state=state, applied=applied, skipped=skipped, scan=scan, next_seq=scan.next_seq)


def replay_into(records: Iterable[Record], apply: Callable[[object, Record], object],
                *, initial: object = None) -> object:
    """The pure half of :func:`recover`: fold records into state, with no file involved."""
    state = initial
    for record in records:
        state = apply(state, record)
    return state


def truncate_to(path: str | os.PathLike[str], size: int) -> None:
    """Cut a log down to ``size`` bytes — how a test (or a disaster) makes a torn tail."""
    with open(path, "r+b") as handle:
        handle.truncate(size)


def flip_byte(path: str | os.PathLike[str], offset: int) -> None:
    """Corrupt one byte in place — the failure a checksum exists to catch."""
    with open(path, "r+b") as handle:
        handle.seek(offset)
        original = handle.read(1)
        if not original:
            raise LogError(f"offset {offset} is past the end of {path}")
        handle.seek(offset)
        handle.write(bytes([original[0] ^ 0xFF]))
