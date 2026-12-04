"""Tests for the write-ahead log: the record format, the scan, the writer, and recovery.

The central property is a sweep: take a valid log and truncate it at **every** byte
offset. For each prefix, the scan must return exactly the records that fit, must call the
remainder ``torn``, and must never raise, never invent a record, and never return a record
whose bytes are not really there.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from solution import cli
from solution.main import (
    HEADER,
    MAX_PAYLOAD,
    RECORD_OVERHEAD,
    Checkpoint,
    CorruptLog,
    LogError,
    Record,
    TornRecord,
    Wal,
    decode,
    encode,
    flip_byte,
    iter_records,
    load_checkpoint,
    peek_length,
    recover,
    replay_into,
    scan_bytes,
    scan_log,
    truncate_to,
    write_checkpoint,
)

PROBLEM = Path(__file__).resolve().parent.parent


class TempDirTest(unittest.TestCase):
    """Every test gets its own directory; a log has no business sharing one."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.log = self.dir / "ops.wal"

    def write(self, blob: bytes) -> Path:
        path = self.dir / "raw.wal"
        path.write_bytes(blob)
        return path


class EncodeDecodeTests(TempDirTest):
    """The record format: 13 bytes of header, the payload, four bytes of CRC."""

    def test_roundtrip(self) -> None:
        self.assertEqual(decode(encode(1, 7, b"hello")), Record(seq=1, kind=7, payload=b"hello"))

    def test_overhead_is_thirteen_plus_four(self) -> None:
        self.assertEqual(RECORD_OVERHEAD, 17)
        self.assertEqual(len(encode(5, 0, b"abc")), 20)

    def test_empty_payload_is_allowed(self) -> None:
        self.assertEqual(decode(encode(1, 0, b"")).payload, b"")

    def test_binary_payload_survives(self) -> None:
        payload = bytes(range(256))
        self.assertEqual(decode(encode(1, 1, payload)).payload, payload)

    def test_unicode_payload_is_just_bytes(self) -> None:
        payload = "কী-বোর্ড".encode()
        self.assertEqual(decode(encode(1, 1, payload)).payload.decode(), "কী-বোর্ড")

    def test_kind_bounds(self) -> None:
        with self.assertRaises(LogError):
            encode(1, -1)
        with self.assertRaises(LogError):
            encode(1, 256)

    def test_sequence_bounds(self) -> None:
        with self.assertRaises(LogError):
            encode(-1, 0)
        with self.assertRaises(LogError):
            encode(2**64, 0)

    def test_payload_must_be_bytes(self) -> None:
        with self.assertRaises(LogError):
            encode(1, 0, "not bytes")  # type: ignore[arg-type]

    def test_decode_several_records_from_one_buffer(self) -> None:
        blob = encode(1, 0, b"a") + encode(2, 1, b"bb")
        first = decode(blob, 0)
        second = decode(blob, RECORD_OVERHEAD + 1)
        self.assertEqual((first.seq, second.seq, second.payload), (1, 2, b"bb"))

    def test_a_short_header_is_torn(self) -> None:
        with self.assertRaises(TornRecord):
            decode(encode(1, 0, b"abc")[:5])

    def test_a_short_payload_is_torn(self) -> None:
        with self.assertRaises(TornRecord):
            decode(encode(1, 0, b"abc")[:14])

    def test_a_short_crc_is_torn(self) -> None:
        with self.assertRaises(TornRecord):
            decode(encode(1, 0, b"abc")[:-1])

    def test_a_changed_payload_is_corrupt(self) -> None:
        blob = bytearray(encode(1, 0, b"abc"))
        blob[HEADER.size] ^= 0xFF
        with self.assertRaises(CorruptLog):
            decode(bytes(blob))

    def test_a_changed_header_is_corrupt(self) -> None:
        blob = bytearray(encode(1, 0, b"abc"))
        blob[8] = 9  # the kind byte is covered by the CRC
        with self.assertRaises(CorruptLog):
            decode(bytes(blob))

    def test_an_absurd_length_is_corrupt_not_a_huge_allocation(self) -> None:
        blob = HEADER.pack(1, 0, MAX_PAYLOAD + 1) + b""
        with self.assertRaises(CorruptLog):
            decode(blob)

    def test_peek_length_matches_the_encoded_size(self) -> None:
        self.assertEqual(peek_length(encode(1, 0, b"abc")), 20)

    def test_peek_length_needs_a_full_header(self) -> None:
        with self.assertRaises(TornRecord):
            peek_length(b"\x01\x02")


class ScanTests(TempDirTest):
    """Scanning is a prefix: it stops at the first record it cannot trust."""

    def test_a_missing_file_is_an_empty_clean_log(self) -> None:
        scan = scan_log(self.dir / "absent.wal")
        self.assertEqual((scan.records, scan.tail, scan.clean), ((), 0, True))

    def test_an_empty_file_is_clean(self) -> None:
        path = self.write(b"")
        self.assertTrue(scan_log(path).clean)

    def test_records_come_back_in_order(self) -> None:
        path = self.write(b"".join(encode(seq, 1, b"x" * seq) for seq in range(1, 5)))
        scan = scan_log(path)
        self.assertEqual([record.seq for record in scan.records], [1, 2, 3, 4])
        self.assertEqual(scan.last_seq, 4)
        self.assertEqual(scan.next_seq, 5)

    def test_truncating_at_every_offset_keeps_exactly_the_complete_records(self) -> None:
        blob = b"".join(encode(seq, seq % 3, bytes([seq]) * seq) for seq in range(1, 6))
        # Where each record ends, so the expectation is computed, not guessed.
        ends, offset, expected = [], 0, []
        for seq in range(1, 6):
            offset += RECORD_OVERHEAD + seq
            ends.append(offset)
            expected.append((seq, seq % 3, bytes([seq]) * seq))

        for cut in range(len(blob) + 1):
            scan = scan_bytes(blob[:cut])
            complete = [entry for entry, end in zip(expected, ends) if end <= cut]
            found = [(record.seq, record.kind, record.payload) for record in scan.records]
            self.assertEqual(found, complete, f"cut at {cut}")

    def test_every_truncation_is_reported_as_torn_never_corrupt(self) -> None:
        blob = b"".join(encode(seq, 0, b"payload") for seq in range(1, 4))
        for cut in range(len(blob)):
            scan = scan_bytes(blob[:cut])
            if scan.tail:
                self.assertIn(scan.reason, ("torn",), f"cut at {cut}")

    def test_a_complete_truncation_is_clean(self) -> None:
        blob = encode(1, 0, b"a") + encode(2, 0, b"bb")
        scan = scan_bytes(blob[:RECORD_OVERHEAD + 1])
        self.assertTrue(scan.clean)
        self.assertEqual(scan.tail, 0)

    def test_a_corrupt_middle_record_stops_the_scan(self) -> None:
        blob = bytearray(encode(1, 0, b"a") + encode(2, 0, b"b") + encode(3, 0, b"c"))
        blob[RECORD_OVERHEAD + 1 + HEADER.size] ^= 0xFF  # payload of record 2
        scan = scan_bytes(bytes(blob))
        self.assertEqual([record.seq for record in scan.records], [1])
        self.assertEqual(scan.reason, "corrupt")

    def test_a_corrupt_last_record_still_reports_the_earlier_ones(self) -> None:
        path = self.write(encode(1, 0, b"a") + encode(2, 0, b"bbbb"))
        flip_byte(path, RECORD_OVERHEAD + 1 + HEADER.size + 1)  # inside record 2's payload
        scan = scan_log(path)
        self.assertEqual([record.seq for record in scan.records], [1])
        self.assertEqual(scan.reason, "corrupt")

    def test_tail_bytes_are_exactly_the_unreadable_remainder(self) -> None:
        blob = encode(1, 0, b"a") + b"\x00" * 7
        scan = scan_bytes(blob)
        self.assertEqual(scan.tail, 7)
        self.assertEqual(scan.valid_bytes, len(blob) - 7)

    def test_scan_result_is_frozen(self) -> None:
        scan = scan_bytes(b"")
        with self.assertRaises(Exception):
            scan.reason = "torn"  # type: ignore[misc]

    def test_iter_records_streams_the_same_records(self) -> None:
        path = self.write(encode(1, 0, b"a") + encode(2, 0, b"b"))
        self.assertEqual([record.seq for record in iter_records(path)], [1, 2])


class WalTests(TempDirTest):
    """The writer: sequence numbers, durability policy, and the repair of a torn tail."""

    def test_append_numbers_records_from_one(self) -> None:
        with Wal(self.log) as wal:
            self.assertEqual([wal.append(1, b"a"), wal.append(1, b"b")], [1, 2])

    def test_a_closed_log_refuses_to_append(self) -> None:
        wal = Wal(self.log)
        wal.close()
        with self.assertRaises(LogError):
            wal.append(1, b"a")

    def test_close_is_idempotent(self) -> None:
        wal = Wal(self.log)
        wal.close()
        wal.close()

    def test_a_fresh_log_is_open(self) -> None:
        with Wal(self.log) as wal:
            self.assertFalse(wal.closed)

    def test_the_context_manager_closes(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
        self.assertTrue(wal.closed)

    def test_reopening_continues_the_sequence(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
        with Wal(self.log) as wal:
            self.assertEqual(wal.next_seq, 2)
            self.assertEqual(wal.append(1, b"b"), 2)

    def test_reopening_repairs_a_torn_tail(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
            wal.append(1, b"b")
        size = self.log.stat().st_size
        truncate_to(self.log, size - 3)

        with Wal(self.log) as wal:
            self.assertEqual(wal.repaired_bytes, 15)
            self.assertEqual(wal.next_seq, 2)
            wal.append(1, b"c")

        scan = scan_log(self.log)
        self.assertTrue(scan.clean)
        self.assertEqual([record.payload for record in scan.records], [b"a", b"c"])

    def test_appending_after_a_repair_is_visible_to_the_next_reader(self) -> None:
        self.log.write_bytes(encode(1, 0, b"a") + encode(2, 0, b"b")[:5])
        with Wal(self.log) as wal:
            wal.append(9, b"new")
        scan = scan_log(self.log)
        self.assertEqual([(record.seq, record.kind) for record in scan.records], [(1, 0), (2, 9)])

    def test_append_many_returns_every_sequence(self) -> None:
        with Wal(self.log) as wal:
            self.assertEqual(wal.append_many([(1, b"a"), (2, b"b")]), [1, 2])

    def test_append_many_with_nothing_to_do_is_a_no_op(self) -> None:
        with Wal(self.log) as wal:
            self.assertEqual(wal.append_many([]), [])
            self.assertEqual(wal.next_seq, 1)

    def test_sync_per_record_fsyncs_each_time(self) -> None:
        with mock.patch("os.fsync") as fsync:
            with Wal(self.log, sync_every="record") as wal:
                wal.append(1, b"a")
                wal.append(1, b"b")
        self.assertGreaterEqual(fsync.call_count, 2)

    def test_group_commit_syncs_once_per_commit(self) -> None:
        with mock.patch("os.fsync") as fsync:
            with Wal(self.log, sync_every="commit") as wal:
                wal.append(1, b"a")
                self.assertEqual(fsync.call_count, 0, "an append must not fsync in commit mode")
                wal.commit()
                self.assertEqual(fsync.call_count, 1)

    def test_never_syncs_until_close(self) -> None:
        with mock.patch("os.fsync") as fsync:
            wal = Wal(self.log, sync_every="never")
            wal.append(1, b"a")
            self.assertEqual(fsync.call_count, 0)
            wal.close()
        self.assertEqual(fsync.call_count, 1)

    def test_an_unknown_sync_policy_is_rejected(self) -> None:
        with self.assertRaises(LogError):
            Wal(self.log, sync_every="sometimes")

    def test_the_parent_directory_is_created(self) -> None:
        nested = self.dir / "a" / "b" / "ops.wal"
        with Wal(nested) as wal:
            wal.append(1, b"a")
        self.assertTrue(nested.exists())

    def test_writing_to_a_missing_directory_is_an_os_error(self) -> None:
        broken = Path("/proc/definitely/not/here/ops.wal")
        with self.assertRaises(OSError):
            Wal(broken)

    def test_payloads_of_every_shape_round_trip(self) -> None:
        payloads = [b"", b"\x00\x01\x02", bytes(range(256)) * 3, "héllo".encode()]
        with Wal(self.log) as wal:
            for payload in payloads:
                wal.append(1, payload)
        self.assertEqual([record.payload for record in iter_records(self.log)], payloads)


class CheckpointTests(TempDirTest):
    """A checkpoint is either the old one or the new one — never half of either."""

    def test_roundtrip(self) -> None:
        path = self.dir / "state.ckpt"
        write_checkpoint(path, 7, {"count": 7})
        checkpoint = load_checkpoint(path)
        self.assertEqual((checkpoint.seq, checkpoint.state), (7, {"count": 7}))

    def test_missing_checkpoint_is_none(self) -> None:
        self.assertIsNone(load_checkpoint(self.dir / "absent.ckpt"))

    def test_unreadable_json_is_reported(self) -> None:
        path = self.dir / "bad.ckpt"
        path.write_text("{not json")
        with self.assertRaises(CorruptLog):
            load_checkpoint(path)

    def test_a_missing_field_is_reported(self) -> None:
        path = self.dir / "bad.ckpt"
        path.write_text('{"version": 1}')
        with self.assertRaises(CorruptLog):
            load_checkpoint(path)

    def test_a_newer_version_is_refused(self) -> None:
        path = self.dir / "future.ckpt"
        path.write_text('{"version": 99, "seq": 1, "state": {}}')
        with self.assertRaises(CorruptLog):
            load_checkpoint(path)

    def test_no_temporary_file_is_left_behind(self) -> None:
        path = self.dir / "state.ckpt"
        write_checkpoint(path, 1, {"count": 1})
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["state.ckpt"])

    def test_overwriting_keeps_the_newest(self) -> None:
        path = self.dir / "state.ckpt"
        write_checkpoint(path, 1, {"count": 1})
        write_checkpoint(path, 2, {"count": 2})
        self.assertEqual(load_checkpoint(path).seq, 2)

    def test_checkpoint_dataclass_is_frozen(self) -> None:
        checkpoint = Checkpoint(seq=1, state={})
        with self.assertRaises(Exception):
            checkpoint.seq = 2  # type: ignore[misc]


class RecoveryTests(TempDirTest):
    """Replay: in order, once, skipping whatever the checkpoint already covered."""

    def apply(self, state: object, record: Record) -> list[bytes]:
        return list(state or []) + [record.payload]

    def test_records_are_applied_in_order(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
            wal.append(1, b"b")
        result = recover(self.log, self.apply)
        self.assertEqual(result.state, [b"a", b"b"])
        self.assertEqual((result.applied, result.skipped, result.next_seq), (2, 0, 3))

    def test_an_empty_log_leaves_the_initial_state_alone(self) -> None:
        result = recover(self.log, self.apply, initial=["seed"])
        self.assertEqual(result.state, ["seed"])
        self.assertEqual(result.applied, 0)

    def test_a_checkpoint_skips_what_it_already_covers(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
            wal.append(1, b"b")
            wal.append(1, b"c")
        result = recover(self.log, self.apply, checkpoint=Checkpoint(seq=2, state=[b"a", b"b"]))
        self.assertEqual(result.state, [b"a", b"b", b"c"])
        self.assertEqual((result.applied, result.skipped), (1, 2))

    def test_a_checkpoint_at_the_end_applies_nothing(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
        result = recover(self.log, self.apply, checkpoint=Checkpoint(seq=1, state=[b"a"]))
        self.assertEqual((result.applied, result.skipped, result.state), (0, 1, [b"a"]))

    def test_a_torn_tail_is_recovered_up_to_the_damage(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
            wal.append(1, b"b")
        truncate_to(self.log, self.log.stat().st_size - 2)
        result = recover(self.log, self.apply)
        self.assertEqual(result.state, [b"a"])
        self.assertFalse(result.clean)
        self.assertEqual(result.scan.reason, "torn")

    def test_recovery_is_idempotent(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
        first = recover(self.log, self.apply)
        second = recover(self.log, self.apply)
        self.assertEqual(first.state, second.state)

    def test_next_seq_points_past_the_last_valid_record(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
        truncate_to(self.log, 0)
        self.assertEqual(recover(self.log, self.apply).next_seq, 1)

    def test_replay_into_is_the_pure_form(self) -> None:
        records = [Record(1, 0, b"a"), Record(2, 0, b"b")]
        self.assertEqual(replay_into(records, self.apply), [b"a", b"b"])

    def test_recovery_result_carries_the_scan(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
        result = recover(self.log, self.apply)
        self.assertEqual(result.scan.last_seq, 1)
        self.assertTrue(result.clean)


class CliTests(TempDirTest):
    """The commands a person types at 3 a.m."""

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def make_log(self, *payloads: bytes) -> Path:
        with Wal(self.log) as wal:
            for payload in payloads:
                wal.append(1, payload)
        return self.log

    def test_append_prints_the_sequence(self) -> None:
        code, out, _ = self.run_cli(["append", "--log", str(self.log), "--kind", "3", "--data", "hi"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.strip())["seq"], 1)
        self.assertEqual(scan_log(self.log).records[0].payload, b"hi")

    def test_append_twice_numbers_them_one_and_two(self) -> None:
        self.run_cli(["append", "--log", str(self.log), "--data", "a"])
        code, out, _ = self.run_cli(["append", "--log", str(self.log), "--data", "b"])
        self.assertEqual((code, json.loads(out.strip())["seq"]), (0, 2))

    def test_dump_prints_jsonl(self) -> None:
        self.make_log(b"a", b"b")
        code, out, _ = self.run_cli(["dump", "--log", str(self.log)])
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([row["seq"] for row in rows], [1, 2])

    def test_dump_limit(self) -> None:
        self.make_log(b"a", b"b", b"c")
        _, out, _ = self.run_cli(["dump", "--log", str(self.log), "--limit", "2"])
        self.assertEqual(len(out.splitlines()), 2)

    def test_verify_reports_a_clean_log(self) -> None:
        self.make_log(b"a")
        code, out, _ = self.run_cli(["verify", "--log", str(self.log)])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.strip())["reason"] is None)

    def test_verify_reports_a_torn_tail_with_exit_one(self) -> None:
        self.make_log(b"a", b"b")
        truncate_to(self.log, self.log.stat().st_size - 4)
        code, out, _ = self.run_cli(["verify", "--log", str(self.log)])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.strip())["reason"], "torn")

    def test_verify_missing_file_is_empty_and_clean(self) -> None:
        code, out, _ = self.run_cli(["verify", "--log", str(self.dir / "absent.wal")])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.strip())["records"], 0)

    def test_stats_counts_by_kind(self) -> None:
        with Wal(self.log) as wal:
            wal.append(1, b"a")
            wal.append(2, b"b")
            wal.append(2, b"c")
        code, out, _ = self.run_cli(["stats", "--log", str(self.log)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.strip())["by_kind"], {"1": 1, "2": 2})

    def test_recover_runs_the_demo_counter(self) -> None:
        self.make_log(b"a", b"b")
        code, out, _ = self.run_cli(["recover", "--log", str(self.log)])
        self.assertEqual(code, 0)
        payload = json.loads(out.strip())
        self.assertEqual((payload["state"]["count"], payload["applied"]), (2, 2))

    def test_recover_with_a_checkpoint_skips(self) -> None:
        self.make_log(b"a", b"b", b"c")
        checkpoint = self.dir / "state.ckpt"
        write_checkpoint(checkpoint, 2, {"count": 2, "last": "b", "kinds": {"1": 2}})
        code, out, _ = self.run_cli(["recover", "--log", str(self.log), "--checkpoint", str(checkpoint)])
        self.assertEqual(code, 0)
        payload = json.loads(out.strip())
        self.assertEqual((payload["applied"], payload["skipped"]), (1, 2))

    def test_recover_can_write_a_checkpoint(self) -> None:
        self.make_log(b"a")
        target = self.dir / "out.ckpt"
        self.run_cli(["recover", "--log", str(self.log), "--write-checkpoint", str(target)])
        self.assertEqual(load_checkpoint(target).seq, 1)

    def test_recover_reports_a_torn_tail_with_exit_one(self) -> None:
        self.make_log(b"a", b"b")
        truncate_to(self.log, self.log.stat().st_size - 2)
        code, out, _ = self.run_cli(["recover", "--log", str(self.log)])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out.strip())["clean"])

    def test_a_bad_kind_is_exit_two(self) -> None:
        code, _, err = self.run_cli(["append", "--log", str(self.log), "--kind", "999"])
        self.assertEqual(code, 2)
        self.assertIn("kind", err)

    def test_an_unreadable_path_is_exit_two(self) -> None:
        code, _, err = self.run_cli(["append", "--log", "/proc/nope/ops.wal", "--data", "x"])
        self.assertEqual(code, 2)
        self.assertIn("error", err)

    def test_help_exits_zero(self) -> None:
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                cli.build_parser().parse_args(["--help"])
        self.assertEqual(caught.exception.code, 0)

    def test_module_entry_point_runs(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "solution.cli", "append", "--log", str(self.dir / "cli.wal"),
             "--data", "hello"],
            cwd=PROBLEM,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.strip())["seq"], 1)


class HelperTests(TempDirTest):
    """The two helpers tests (and disaster drills) are built from."""

    def test_truncate_to_cuts_the_file(self) -> None:
        self.log.write_bytes(b"0123456789")
        truncate_to(self.log, 4)
        self.assertEqual(self.log.read_bytes(), b"0123")

    def test_flip_byte_changes_exactly_one_byte(self) -> None:
        self.log.write_bytes(b"\x00\x01\x02")
        flip_byte(self.log, 1)
        self.assertEqual(self.log.read_bytes(), b"\x00\xfe\x02")

    def test_flipping_past_the_end_is_an_error(self) -> None:
        self.log.write_bytes(b"ab")
        with self.assertRaises(LogError):
            flip_byte(self.log, 5)


if __name__ == "__main__":
    unittest.main()
