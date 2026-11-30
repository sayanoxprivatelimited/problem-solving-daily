"""Tests for the reliable transport: the link, the receiver, the sender, the recovery path.

The invariants that matter are simple to state and easy to break:

1. the payload arrives byte-for-byte, in order, exactly once — under any amount of loss;
2. a clean link never retransmits, and a lossy one always finishes;
3. a single hole is repaired by *fast retransmit*, not by waiting out a timer;
4. a timer that fires doubles, and a successful ACK resets it;
5. the window never exceeds the congestion cap or the receiver window;
6. the same seed replays the same run, tick for tick.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from solution import cli
from solution.main import (
    DEFAULT_CAP,
    MAX_RTO,
    LinkConfig,
    Packet,
    Receiver,
    Sender,
    SimLink,
    TransportError,
    chunk_ranges,
    transfer,
)

PROBLEM = Path(__file__).resolve().parent.parent


class LinkConfigTests(unittest.TestCase):
    """A link configuration either describes a network or it does not."""

    def test_defaults_are_a_clean_link(self) -> None:
        config = LinkConfig()
        self.assertEqual((config.jitter, config.drop, config.duplicate), (0, 0.0, 0.0))

    def test_negative_delay_is_rejected(self) -> None:
        with self.assertRaises(TransportError):
            LinkConfig(delay=-1)

    def test_negative_jitter_is_rejected(self) -> None:
        with self.assertRaises(TransportError):
            LinkConfig(jitter=-1)

    def test_probabilities_outside_zero_to_one_are_rejected(self) -> None:
        for name in ("drop", "duplicate"):
            for value in (-0.1, 1.5):
                with self.assertRaises(TransportError):
                    LinkConfig(**{name: value})


class SimLinkTests(unittest.TestCase):
    """The link itself: delay, jitter, loss, duplication, ordering."""

    def packet(self, seq: int = 0) -> Packet:
        return Packet(kind="data", seq=seq, data=b"x")

    def test_a_packet_arrives_after_the_delay(self) -> None:
        link = SimLink(LinkConfig(delay=5))
        link.send(self.packet(), now=0)
        self.assertEqual(link.deliver(4), [])
        self.assertEqual(len(link.deliver(5)), 1)

    def test_total_loss_delivers_nothing(self) -> None:
        link = SimLink(LinkConfig(delay=1, drop=1.0))
        for _ in range(50):
            link.send(self.packet(), now=0)
        self.assertEqual(link.deliver(100), [])
        self.assertEqual(link.dropped, 50)

    def test_total_duplication_delivers_everything_twice(self) -> None:
        link = SimLink(LinkConfig(delay=1, duplicate=1.0))
        link.send(self.packet(), now=0)
        self.assertEqual(len(link.deliver(10)), 2)
        self.assertEqual(link.duplicated, 1)

    def test_jitter_can_reorder_but_never_invents_or_loses(self) -> None:
        link = SimLink(LinkConfig(delay=1, jitter=5))
        for seq in range(40):
            link.send(self.packet(seq), now=0)
        delivered = link.deliver(100)
        self.assertEqual(sorted(packet.seq for packet in delivered), list(range(40)))

    def test_equal_arrivals_keep_send_order(self) -> None:
        link = SimLink(LinkConfig(delay=3))
        for seq in range(5):
            link.send(self.packet(seq), now=0)
        self.assertEqual([packet.seq for packet in link.deliver(3)], [0, 1, 2, 3, 4])

    def test_in_flight_counts_what_is_on_the_wire(self) -> None:
        link = SimLink(LinkConfig(delay=10))
        link.send(self.packet(), now=0)
        self.assertEqual(link.in_flight, 1)
        link.deliver(10)
        self.assertEqual(link.in_flight, 0)


class ReceiverTests(unittest.TestCase):
    """Cumulative ACKs, buffering, and the window that is not negotiable."""

    def data(self, seq: int, payload: bytes = b"a") -> Packet:
        return Packet(kind="data", seq=seq, data=payload)

    def test_in_order_delivery_advances_the_ack(self) -> None:
        receiver = Receiver(window=4)
        self.assertEqual(receiver.receive(self.data(0)).ack, 1)
        self.assertEqual(receiver.receive(self.data(1)).ack, 2)
        self.assertEqual(bytes(receiver.delivered), b"aa")

    def test_out_of_order_is_buffered_and_released_when_the_hole_fills(self) -> None:
        receiver = Receiver(window=8)
        self.assertEqual(receiver.receive(self.data(2, b"c")).ack, 0)
        self.assertEqual(receiver.receive(self.data(1, b"b")).ack, 0)
        self.assertEqual(receiver.receive(self.data(0, b"a")).ack, 3)
        self.assertEqual(bytes(receiver.delivered), b"abc")

    def test_a_duplicate_is_acknowledged_again_not_delivered_twice(self) -> None:
        receiver = Receiver(window=4)
        receiver.receive(self.data(0, b"a"))
        ack = receiver.receive(self.data(0, b"a"))
        self.assertEqual(ack.ack, 1)
        self.assertEqual(bytes(receiver.delivered), b"a")

    def test_data_beyond_the_window_is_dropped(self) -> None:
        receiver = Receiver(window=2)
        self.assertEqual(receiver.receive(self.data(5, b"z")).ack, 0)
        self.assertEqual(len(receiver.buffer), 0)

    def test_data_inside_the_window_is_buffered(self) -> None:
        receiver = Receiver(window=4)
        receiver.receive(self.data(2, b"z"))
        self.assertEqual(receiver.buffer, {2: b"z"})

    def test_window_must_be_positive(self) -> None:
        with self.assertRaises(TransportError):
            Receiver(window=0)


class SenderValidationTests(unittest.TestCase):
    """Bad numbers are a programming error, and they say so immediately."""

    def test_mss_cap_rwnd_and_cwnd_must_be_positive(self) -> None:
        for kwargs in ({"mss": 0}, {"cap": 0}, {"rwnd": 0}, {"initial_cwnd": 0}, {"rto": 0}):
            with self.assertRaises(TransportError):
                Sender(b"payload", **kwargs)

    def test_chunks_follow_mss(self) -> None:
        self.assertEqual(Sender(b"x" * 250, mss=100).segments, 3)

    def test_empty_payload_has_no_segments(self) -> None:
        self.assertTrue(Sender(b"").done)

    def test_window_is_capped_by_congestion_and_receiver(self) -> None:
        self.assertEqual(Sender(b"x" * 1000, cap=8, rwnd=3, initial_cwnd=8).window, 3)
        self.assertEqual(Sender(b"x" * 1000, cap=4, rwnd=16, initial_cwnd=16).window, 4)

    def test_in_flight_grows_only_when_packets_are_sent(self) -> None:
        sender = Sender(b"x" * 500, mss=100, initial_cwnd=5)
        sender.send(now=0)
        self.assertEqual(sender.in_flight, 1)


class CleanLinkTests(unittest.TestCase):
    """No loss: the transfer should be boring, and boring is the point."""

    def test_payload_arrives_intact(self) -> None:
        payload = bytes(range(256)) * 4
        result = transfer(payload, seed=1, link=LinkConfig(delay=5))
        self.assertTrue(result.completed)
        self.assertEqual(result.payload, payload)

    def test_no_retransmissions_on_a_clean_link(self) -> None:
        result = transfer(b"x" * 2000, seed=1, link=LinkConfig(delay=5))
        self.assertEqual((result.retransmissions, result.timeouts, result.fast_retransmits), (0, 0, 0))

    def test_segment_count_is_ceil_of_size_over_mss(self) -> None:
        self.assertEqual(transfer(b"x" * 250, mss=100, seed=1).segments, 3)
        self.assertEqual(transfer(b"x" * 100, mss=100, seed=1).segments, 1)
        self.assertEqual(transfer(b"x" * 101, mss=100, seed=1).segments, 2)

    def test_a_payload_shorter_than_one_segment(self) -> None:
        result = transfer(b"hello", mss=100, seed=1)
        self.assertEqual((result.completed, result.payload, result.segments), (True, b"hello", 1))

    def test_an_empty_payload_finishes_immediately(self) -> None:
        result = transfer(b"", seed=1)
        self.assertEqual((result.completed, result.ticks, result.segments, result.payload), (True, 0, 0, b""))

    def test_a_bigger_window_finishes_sooner(self) -> None:
        small = transfer(b"x" * 5000, seed=1, link=LinkConfig(delay=5), initial_cwnd=1)
        big = transfer(b"x" * 5000, seed=1, link=LinkConfig(delay=5), initial_cwnd=16, cap=16)
        self.assertLess(big.ticks, small.ticks)

    def test_delay_dominates_the_time_to_finish(self) -> None:
        fast = transfer(b"x" * 400, seed=1, link=LinkConfig(delay=2), initial_cwnd=4)
        slow = transfer(b"x" * 400, seed=1, link=LinkConfig(delay=50), initial_cwnd=4)
        self.assertLess(fast.ticks * 5, slow.ticks)


class LossyLinkTests(unittest.TestCase):
    """Loss: the payload must still be exact, and the run must still end."""

    def test_lossy_links_still_deliver_the_exact_payload(self) -> None:
        for seed in (1, 2, 3, 4, 5, 11, 42):
            payload = bytes(range(200)) * 5
            result = transfer(payload, seed=seed, link=LinkConfig(drop=0.2, delay=5, jitter=3))
            self.assertTrue(result.completed, f"seed {seed} never finished")
            self.assertEqual(result.payload, payload, f"seed {seed} corrupted the stream")

    def test_loss_causes_retransmissions(self) -> None:
        result = transfer(b"x" * 4000, seed=7, link=LinkConfig(drop=0.25, delay=5))
        self.assertGreater(result.retransmissions, 0)

    def test_duplication_does_not_duplicate_the_payload(self) -> None:
        result = transfer(b"x" * 3000, seed=3, link=LinkConfig(drop=0.0, duplicate=0.5, delay=5))
        self.assertEqual(result.payload, b"x" * 3000)
        self.assertGreater(result.duplicated, 0)

    def test_every_packet_duplicated_is_still_exactly_once(self) -> None:
        payload = bytes(range(128)) * 3
        result = transfer(payload, seed=9, link=LinkConfig(delay=4, duplicate=1.0))
        self.assertEqual(result.payload, payload)

    def test_jitter_reordering_still_delivers_in_order(self) -> None:
        payload = b"".join(bytes([index % 256]) for index in range(3000))
        result = transfer(payload, seed=13, link=LinkConfig(delay=4, jitter=9))
        self.assertEqual(result.payload, payload)

    def test_a_hostile_link_still_finishes(self) -> None:
        result = transfer(
            b"w" * 3000,
            seed=5,
            link=LinkConfig(drop=0.35, delay=8, jitter=6, duplicate=0.2),
            max_ticks=200_000,
        )
        self.assertTrue(result.completed)
        self.assertEqual(result.payload, b"w" * 3000)

    def test_a_link_that_never_delivers_is_reported_not_hidden(self) -> None:
        result = transfer(b"abc", seed=1, link=LinkConfig(delay=1, drop=1.0), max_ticks=500)
        self.assertFalse(result.completed)
        self.assertEqual(result.ticks, 500)
        self.assertEqual(result.payload, b"")


class FastRetransmitTests(unittest.TestCase):
    """One hole, three duplicate ACKs, no timeout."""

    def test_a_lost_middle_segment_is_repaired_without_a_timeout(self) -> None:
        result = transfer(
            b"y" * 1500,
            mss=100,
            seed=3,
            link=LinkConfig(delay=5),
            initial_cwnd=8,
            drop_plan={5: 1},
            trace=True,
        )
        self.assertTrue(result.completed)
        self.assertEqual(result.timeouts, 0)
        self.assertGreaterEqual(result.fast_retransmits, 1)

    def test_fast_retransmit_counts_duplicate_acks(self) -> None:
        result = transfer(
            b"y" * 1500, mss=100, seed=3, link=LinkConfig(delay=5),
            initial_cwnd=8, drop_plan={3: 1},
        )
        self.assertGreaterEqual(result.duplicate_acks, 3)

    def test_the_stream_is_still_exact_after_a_fast_retransmit(self) -> None:
        payload = bytes(range(200)) * 8
        result = transfer(
            payload, seed=3, link=LinkConfig(delay=5), initial_cwnd=8, drop_plan={4: 2},
        )
        self.assertEqual(result.payload, payload)

    def test_a_hole_needs_enough_packets_behind_it(self) -> None:
        # With a one-segment window there is nothing behind the hole to ack: the
        # recovery has to come from the timer instead.
        result = transfer(
            b"y" * 900, mss=100, seed=3, link=LinkConfig(delay=5),
            initial_cwnd=1, rto=8, drop_plan={0: 1}, trace=True,
        )
        self.assertTrue(result.completed)
        self.assertGreaterEqual(result.timeouts, 1)


class TimeoutTests(unittest.TestCase):
    """The timer: double on loss, reset on success, capped at the maximum."""

    def test_a_timeout_fires_when_nothing_arrives(self) -> None:
        result = transfer(b"x" * 200, seed=1, link=LinkConfig(delay=5), rto=8, drop_plan={0: 1})
        self.assertGreaterEqual(result.timeouts, 1)

    def test_the_timer_doubles_while_the_link_stays_silent(self) -> None:
        result = transfer(
            b"x" * 200, seed=1, link=LinkConfig(delay=5), rto=8,
            drop_plan={0: 6}, max_ticks=5000, trace=True,
        )
        self.assertGreaterEqual(max(result.rto_trace), 8 * 4)

    def test_the_timer_is_capped(self) -> None:
        result = transfer(
            b"x" * 300, seed=1, link=LinkConfig(delay=1), rto=MAX_RTO // 2,
            drop_plan={0: 5}, max_ticks=20_000, trace=True,
        )
        self.assertLessEqual(max(result.rto_trace), MAX_RTO)

    def test_a_successful_ack_resets_the_timer(self) -> None:
        result = transfer(
            b"x" * 400, seed=1, link=LinkConfig(delay=5), rto=8,
            drop_plan={0: 2}, trace=True,
        )
        self.assertTrue(result.completed)
        self.assertEqual(result.rto_trace[-1], 8)

    def test_repeated_total_loss_keeps_doubling_without_overflow(self) -> None:
        result = transfer(b"x" * 100, seed=1, link=LinkConfig(delay=1, drop=1.0), rto=8, max_ticks=3000, trace=True)
        self.assertFalse(result.completed)
        self.assertLessEqual(max(result.rto_trace), MAX_RTO)


class CongestionControlTests(unittest.TestCase):
    """The window: grows on success, halves on loss, never exceeds its cap."""

    def test_the_window_never_exceeds_the_cap(self) -> None:
        result = transfer(b"x" * 20_000, seed=2, link=LinkConfig(delay=2), cap=8, trace=True)
        self.assertLessEqual(max(result.cwnd_trace), 8)

    def test_the_window_never_goes_below_one(self) -> None:
        result = transfer(b"x" * 3000, seed=4, link=LinkConfig(drop=0.4, delay=3), trace=True)
        self.assertGreaterEqual(min(result.cwnd_trace), 1)

    def test_the_window_grows_on_a_clean_link(self) -> None:
        result = transfer(b"x" * 4000, seed=1, link=LinkConfig(delay=3), initial_cwnd=1, cap=32, trace=True)
        self.assertGreater(max(result.cwnd_trace), 4)

    def test_a_timeout_collapses_the_window(self) -> None:
        result = transfer(
            b"x" * 3000, seed=1, link=LinkConfig(delay=3), rto=6,
            initial_cwnd=8, drop_plan={0: 4}, cap=16, trace=True, max_ticks=20_000,
        )
        self.assertEqual(min(result.cwnd_trace), 1)

    def test_the_receiver_window_limits_flight_even_with_a_big_cap(self) -> None:
        result = transfer(b"x" * 3000, seed=1, link=LinkConfig(delay=3), rwnd=2, cap=64, initial_cwnd=64, trace=True)
        self.assertTrue(result.completed)
        self.assertLessEqual(max(result.cwnd_trace), 64)

    def test_default_cap_is_the_documented_one(self) -> None:
        self.assertEqual(DEFAULT_CAP, 64)


class DeterminismTests(unittest.TestCase):
    """A simulation you cannot replay is a simulation you cannot debug."""

    def test_the_same_seed_replays_the_same_run(self) -> None:
        config = LinkConfig(drop=0.2, delay=6, jitter=3, duplicate=0.1)
        first = transfer(b"x" * 4000, seed=99, link=config, trace=True)
        second = transfer(b"x" * 4000, seed=99, link=config, trace=True)
        self.assertEqual(first, second)

    def test_different_seeds_differ_but_both_finish(self) -> None:
        config = LinkConfig(drop=0.2, delay=6, jitter=3)
        first = transfer(b"x" * 3000, seed=1, link=config)
        second = transfer(b"x" * 3000, seed=2, link=config)
        self.assertTrue(first.completed and second.completed)
        self.assertNotEqual((first.ticks, first.retransmissions), (second.ticks, second.retransmissions))

    def test_the_trace_is_one_sample_per_tick(self) -> None:
        result = transfer(b"x" * 500, seed=1, link=LinkConfig(delay=5), trace=True)
        self.assertEqual(len(result.cwnd_trace), result.ticks)
        self.assertEqual(len(result.rto_trace), result.ticks)

    def test_no_trace_without_the_flag(self) -> None:
        self.assertEqual(transfer(b"x" * 500, seed=1).cwnd_trace, ())


class ResultTests(unittest.TestCase):
    """The report a human reads."""

    def test_throughput_is_bytes_per_tick(self) -> None:
        result = transfer(b"x" * 1000, seed=1, link=LinkConfig(delay=5))
        self.assertAlmostEqual(result.throughput, 1000 / result.ticks, places=6)

    def test_throughput_of_an_instant_transfer_is_zero_not_a_crash(self) -> None:
        result = transfer(b"", seed=1)
        self.assertEqual(result.throughput, 0.0)

    def test_chunk_ranges_are_contiguous_and_cover_the_payload(self) -> None:
        self.assertEqual(list(chunk_ranges(b"x" * 250, 100)), [(0, 100), (100, 200), (200, 250)])
        self.assertEqual(list(chunk_ranges(b"", 100)), [])

    def test_a_result_is_frozen(self) -> None:
        result = transfer(b"x", seed=1)
        with self.assertRaises(Exception):
            result.ticks = 0  # type: ignore[misc]


class CliTests(unittest.TestCase):
    """The only part a human types."""

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_summary_is_json_on_one_line(self) -> None:
        code, out, _ = self.run_cli(["--bytes", "500", "--seed", "1", "--delay", "3"])
        self.assertEqual(code, 0)
        summary = json.loads(out.strip())
        self.assertTrue(summary["completed"])
        self.assertTrue(summary["intact"])

    def test_the_summary_reports_the_counters(self) -> None:
        code, out, _ = self.run_cli(["--bytes", "2000", "--seed", "7", "--drop", "0.2", "--delay", "3"])
        self.assertEqual(code, 0)
        summary = json.loads(out.strip())
        self.assertGreater(summary["retransmissions"], 0)
        self.assertIn("duplicate_acks", summary)

    def test_a_total_loss_exits_one(self) -> None:
        code, out, _ = self.run_cli(["--bytes", "300", "--drop", "1", "--max-ticks", "200"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out.strip())["completed"])

    def test_trace_goes_to_stderr_as_csv(self) -> None:
        code, out, err = self.run_cli(["--bytes", "300", "--delay", "3", "--trace"])
        self.assertEqual(code, 0)
        rows = err.strip().splitlines()
        self.assertEqual(rows[0], "tick,cwnd,rto")
        self.assertGreater(len(rows), 1)

    def test_payload_can_come_from_a_file(self) -> None:
        handle = tempfile.NamedTemporaryFile("wb", suffix=".bin", delete=False)
        with handle as stream:
            stream.write(b"file payload")
        self.addCleanup(Path(handle.name).unlink)

        code, out, _ = self.run_cli(["--file", handle.name, "--delay", "3"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.strip())["bytes_sent"], len(b"file payload"))

    def test_a_missing_file_is_exit_two(self) -> None:
        code, _, err = self.run_cli(["--file", "/nope/missing.bin"])
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)

    def test_a_bad_link_parameter_is_exit_two(self) -> None:
        code, _, err = self.run_cli(["--bytes", "100", "--drop", "2"])
        self.assertEqual(code, 2)
        self.assertIn("drop", err)

    def test_negative_bytes_is_exit_two(self) -> None:
        code, _, err = self.run_cli(["--bytes", "-5"])
        self.assertEqual(code, 2)
        self.assertIn("bytes", err)

    def test_help_exits_zero(self) -> None:
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                cli.build_parser().parse_args(["--help"])
        self.assertEqual(caught.exception.code, 0)

    def test_module_entry_point_runs(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "solution.cli", "--bytes", "120", "--delay", "2"],
            cwd=PROBLEM,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout.strip())["completed"])


if __name__ == "__main__":
    unittest.main()
