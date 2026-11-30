r"""A reliable byte stream over a link that drops, delays and duplicates packets.

TCP's reliability is usually described as three ideas — sequence numbers, cumulative
acknowledgements, retransmission — and that description is true and useless: it says
nothing about *when* to retransmit, how much to have in flight, or what to do when the
network is the reason the packets are not arriving. Those three decisions are the whole
problem, and they are the ones that fail in production:

* retransmit too eagerly and you turn a 1% loss into congestion collapse;
* retransmit too lazily and one dropped packet stalls the stream for a second;
* treat every loss as congestion and you back off on a link that is merely noisy.

This module is a **deterministic simulation** of that machinery. There is no real time
and no real socket: a seeded pseudo-random link decides what to drop, how long each
packet takes and what to duplicate, so every run is reproducible to the tick and the
tests can assert on the exact recovery path.

    >>> r = transfer(b"x" * 250, mss=100, seed=1)
    >>> r.completed, r.payload == b"x" * 250, r.segments
    (True, True, 3)

    >>> r.retransmissions, r.timeouts
    (0, 0)

A link that drops everything never finishes — and it says so instead of pretending:

    >>> transfer(b"abc", seed=1, link=LinkConfig(drop=1.0), max_ticks=500).completed
    False

A lossy link still delivers the stream byte-for-byte, in order, exactly once:

    >>> lossy = LinkConfig(drop=0.2, delay=5, jitter=4)
    >>> r = transfer(bytes(range(256)) * 20, seed=7, link=lossy)
    >>> r.completed, r.payload == bytes(range(256)) * 20, r.retransmissions > 0
    (True, True, True)

The recovery path is observable: a single lost segment is repaired by *fast retransmit*
(the duplicate ACKs from the segments behind it), not by waiting out a timeout.

    >>> r = transfer(b"y" * 1500, mss=100, seed=3, link=LinkConfig(delay=5),
    ...              initial_cwnd=8, drop_plan={5: 1})
    >>> r.timeouts, r.fast_retransmits >= 1
    (0, True)
"""
from __future__ import annotations

import heapq
import random
from dataclasses import dataclass, field
from typing import Iterable, Literal, Sequence

__all__ = [
    "DEFAULT_CAP",
    "MAX_RTO",
    "MIN_RTO",
    "LinkConfig",
    "Packet",
    "Receiver",
    "Result",
    "Sender",
    "SimLink",
    "TransportError",
    "transfer",
]

#: Packets are measured in segments; the cap is where "more in flight" stops helping.
DEFAULT_CAP = 64
MIN_RTO = 4
MAX_RTO = 1024


class TransportError(ValueError):
    """Raised for a configuration that cannot describe a link or a sender."""


@dataclass(frozen=True, slots=True)
class LinkConfig:
    """What the network does to packets. All probabilities are per packet."""

    delay: int = 10
    jitter: int = 0
    drop: float = 0.0
    duplicate: float = 0.0

    def __post_init__(self) -> None:
        if self.delay < 0:
            raise TransportError(f"delay must be >= 0, got {self.delay}")
        if self.jitter < 0:
            raise TransportError(f"jitter must be >= 0, got {self.jitter}")
        for name in ("drop", "duplicate"):
            value = getattr(self, name)
            if not 0.0 <= value <= 1.0:
                raise TransportError(f"{name} must be within [0, 1], got {value}")


@dataclass(frozen=True, slots=True)
class Packet:
    """One wire packet: data with a sequence number, or a cumulative acknowledgement."""

    kind: Literal["data", "ack"]
    seq: int = 0
    data: bytes = b""
    ack: int = 0
    retransmission: bool = False
    sent_at: int = 0


@dataclass
class SimLink:
    """A seeded, deterministic link: delay + jitter, loss, duplication, reordering.

    Packets are scheduled into a heap keyed by ``(arrival, sequence)``, so two packets
    with the same arrival time are delivered in the order they were sent — jitter can
    reorder them, tie-breaking cannot.
    """

    config: LinkConfig = field(default_factory=LinkConfig)
    rng: random.Random = field(default_factory=lambda: random.Random(0))

    def __post_init__(self) -> None:
        self._queue: list[tuple[int, int, Packet]] = []
        self._order = 0
        self.dropped = 0
        self.duplicated = 0
        self.sent = 0

    def send(self, packet: Packet, now: int) -> None:
        """Put a packet on the wire at tick ``now``; it may be dropped or duplicated."""
        self.sent += 1
        if self.config.drop and self.rng.random() < self.config.drop:
            self.dropped += 1
            return

        copies = 1
        if self.config.duplicate and self.rng.random() < self.config.duplicate:
            copies = 2
            self.duplicated += 1

        for _ in range(copies):
            arrival = now + self.config.delay
            if self.config.jitter:
                arrival += self.rng.randint(0, self.config.jitter)
            heapq.heappush(self._queue, (arrival, self._order, packet))
            self._order += 1

    def deliver(self, now: int) -> list[Packet]:
        """Everything that has arrived by tick ``now``, in arrival order."""
        out: list[Packet] = []
        while self._queue and self._queue[0][0] <= now:
            _, _, packet = heapq.heappop(self._queue)
            out.append(packet)
        return out

    @property
    def in_flight(self) -> int:
        return len(self._queue)


class Receiver:
    """Cumulative-ACK receiver with a bounded out-of-order buffer.

    It accepts only what fits its window; anything beyond it is dropped on the floor and
    the sender will discover that by timing out, which is exactly what a real receiver
    does with a full socket buffer.
    """

    __slots__ = ("window", "expected", "buffer", "delivered")

    def __init__(self, window: int = 16) -> None:
        if window < 1:
            raise TransportError(f"receiver window must be >= 1, got {window}")
        self.window = window
        self.expected = 0
        self.buffer: dict[int, bytes] = {}
        self.delivered = bytearray()

    def receive(self, packet: Packet) -> Packet:
        """Take a data packet, return the acknowledgement it deserves."""
        seq = packet.seq
        if seq == self.expected:
            self.delivered.extend(packet.data)
            self.expected += 1
            while self.expected in self.buffer:
                self.delivered.extend(self.buffer.pop(self.expected))
                self.expected += 1
        elif seq > self.expected:
            if seq < self.expected + self.window:
                self.buffer.setdefault(seq, packet.data)
        # seq < expected: a duplicate of something already delivered — ack it again,
        # which is what tells the sender its retransmission worked.

        return Packet(kind="ack", ack=self.expected)


class Sender:
    """The sending half: a window, a timer, and Reno-flavoured congestion control."""

    __slots__ = (
        "chunks", "rto", "base_rto", "cap", "rwnd", "base", "next_seq", "cwnd", "ssthresh",
        "initial_cwnd",
        "cmax", "deadline", "dup_acks", "retransmissions", "timeouts",
        "fast_retransmits", "duplicate_acks", "first_ack_seen",
    )

    def __init__(self, payload: bytes, mss: int = 100, rto: int = 40,
                 cap: int = DEFAULT_CAP, rwnd: int = 16, initial_cwnd: float = 1.0) -> None:
        if mss < 1:
            raise TransportError(f"mss must be >= 1, got {mss}")
        if rto < 1:
            raise TransportError(f"rto must be >= 1, got {rto}")
        if cap < 1:
            raise TransportError(f"congestion cap must be >= 1, got {cap}")
        if rwnd < 1:
            raise TransportError(f"receiver window must be >= 1, got {rwnd}")
        if initial_cwnd < 1:
            raise TransportError(f"initial cwnd must be >= 1, got {initial_cwnd}")

        self.chunks = [payload[i:i + mss] for i in range(0, len(payload), mss)]
        #: Karn's rule, cheaply: one timeout doubles the timer, one good ACK resets it.
        self.base_rto = rto
        self.rto = rto
        self.cap = cap
        self.rwnd = rwnd
        self.base = 0
        self.next_seq = 0
        #: Initial window: 1 is the textbook value, 8–10 is what real stacks use. It is a
        #: knob here because "how many packets does it take to notice a hole?" depends on it.
        self.initial_cwnd = float(initial_cwnd)
        self.cwnd = float(initial_cwnd)
        self.cmax = float(cap)
        self.ssthresh = float(cap)
        self.deadline: int | None = None
        self.dup_acks = 0
        self.first_ack_seen = False
        self.retransmissions = 0
        self.timeouts = 0
        self.fast_retransmits = 0
        self.duplicate_acks = 0

    @property
    def segments(self) -> int:
        return len(self.chunks)

    @property
    def done(self) -> bool:
        return self.base >= len(self.chunks)

    @property
    def window(self) -> int:
        """What may be in flight right now: congestion window ∩ receiver window."""
        return max(1, min(int(self.cwnd), self.rwnd, self.cap))

    @property
    def in_flight(self) -> int:
        return self.next_seq - self.base

    def can_send(self) -> bool:
        return not self.done and self.in_flight < self.window and self.next_seq < self.segments

    def send(self, now: int) -> Packet:
        """Hand out the next packet the window allows and start the timer if needed."""
        packet = Packet(kind="data", seq=self.next_seq, data=self.chunks[self.next_seq], sent_at=now)
        self.next_seq += 1
        if self.deadline is None:
            self.deadline = now + self.rto
        return packet

    def retransmit(self, now: int, *, fast: bool) -> Packet:
        """Resend the oldest unacknowledged segment, and react to *why* we are resending."""
        packet = Packet(
            kind="data",
            seq=self.base,
            data=self.chunks[self.base],
            retransmission=True,
            sent_at=now,
        )
        self.retransmissions += 1
        if fast:
            # Three duplicate ACKs mean the pipe still carries packets: cut the window in
            # half and keep going, rather than collapsing to one segment.
            self.fast_retransmits += 1
            self.ssthresh = max(2.0, self.cwnd / 2)
            self.cwnd = self.ssthresh
        else:
            # A timeout is the network telling you nothing is moving: slow start again.
            self.timeouts += 1
            self.ssthresh = max(2.0, self.cwnd / 2)
            self.cwnd = 1.0
            self.rto = min(MAX_RTO, self.rto * 2)
        self.dup_acks = 0
        self.deadline = now + self.rto
        return packet

    def on_ack(self, packet: Packet, now: int) -> None:
        """Apply a cumulative ACK: advance, grow the window, or count a duplicate."""
        ack = packet.ack
        if ack > self.base:
            newly = ack - self.base
            self.base = ack
            self.next_seq = max(self.next_seq, self.base)
            self.dup_acks = 0
            self.first_ack_seen = True
            self.rto = self.base_rto

            if self.cwnd < self.ssthresh:
                self.cwnd = min(self.cmax, self.cwnd + newly)          # slow start
            else:
                self.cwnd = min(self.cmax, self.cwnd + newly / max(self.cwnd, 1.0))  # AIMD
            self.deadline = now + self.rto if self.in_flight > 0 else None
            return

        # An ACK that does not advance `base` is a duplicate: evidence of a hole.
        self.duplicate_acks += 1
        self.dup_acks += 1

    def timed_out(self, now: int) -> bool:
        """Nothing in flight means nothing to time out — a quiet window is not a loss."""
        return (
            self.deadline is not None
            and self.in_flight > 0
            and now >= self.deadline
            and not self.done
        )


@dataclass(frozen=True, slots=True)
class Result:
    """Everything a test (or a curious human) needs to know about one transfer."""

    payload: bytes
    completed: bool
    ticks: int
    segments: int
    retransmissions: int
    timeouts: int
    fast_retransmits: int
    duplicate_acks: int
    dropped: int
    duplicated: int
    cwnd_trace: tuple[float, ...] = ()
    rto_trace: tuple[int, ...] = ()

    @property
    def throughput(self) -> float:
        """Delivered bytes per tick — the number congestion control exists to protect."""
        return 0.0 if self.ticks <= 0 else len(self.payload) / self.ticks


def transfer(
    payload: bytes,
    *,
    mss: int = 100,
    seed: int = 0,
    link: LinkConfig | None = None,
    rto: int | None = None,
    cap: int = DEFAULT_CAP,
    rwnd: int = 16,
    initial_cwnd: float = 1.0,
    max_ticks: int = 100_000,
    trace: bool = False,
    drop_plan: dict[int, int] | None = None,
) -> Result:
    """Push ``payload`` through a simulated link and report what happened.

    ``drop_plan`` drops the next ``n`` transmissions of segment ``seq`` before the random
    link sees them — a way to write a test for one specific loss without hunting for a
    seed that happens to produce it.
    """
    config = link or LinkConfig()
    # Default timer: four round trips, which is generous enough that a clean link never
    # times out and tight enough that a test can see the backoff happen.
    timer = rto if rto is not None else max(MIN_RTO, 4 * (config.delay + config.jitter) + 1)
    sim = SimLink(config, random.Random(seed))
    sender = Sender(payload, mss=mss, rto=timer, cap=cap, rwnd=rwnd, initial_cwnd=initial_cwnd)
    receiver = Receiver(window=rwnd)
    plan = dict(drop_plan or {})

    cwnd_trace: list[float] = []
    rto_trace: list[int] = []
    now = 0

    while now < max_ticks and not sender.done:
        # 1. Deliver what has arrived.
        for packet in sim.deliver(now):
            if packet.kind == "data":
                ack = receiver.receive(packet)
                sim.send(ack, now)
            else:
                sender.on_ack(packet, now)

        # 2. A timeout means the oldest segment is gone: back off and resend it.
        while sender.timed_out(now) and not sender.done:
            packet = sender.retransmit(now, fast=False)
            if plan.get(packet.seq, 0) > 0:
                plan[packet.seq] -= 1  # this retransmission is lost too, on purpose
            else:
                sim.send(packet, now)

        # 3. Three duplicate ACKs are a fast retransmit — no waiting for the timer.
        while sender.dup_acks >= 3 and not sender.done:
            packet = sender.retransmit(now, fast=True)
            if plan.get(packet.seq, 0) > 0:
                plan[packet.seq] -= 1
            else:
                sim.send(packet, now)

        # 4. Fill the window.
        while sender.can_send():
            packet = sender.send(now)
            if plan.get(packet.seq, 0) > 0:
                plan[packet.seq] -= 1  # lost on the wire, never reaches the link
            else:
                sim.send(packet, now)

        if trace:
            cwnd_trace.append(sender.cwnd)
            rto_trace.append(sender.rto)
        now += 1

    return Result(
        payload=bytes(receiver.delivered),
        completed=sender.done,
        ticks=now,
        segments=sender.segments,
        retransmissions=sender.retransmissions,
        timeouts=sender.timeouts,
        fast_retransmits=sender.fast_retransmits,
        duplicate_acks=sender.duplicate_acks,
        dropped=sim.dropped,
        duplicated=sim.duplicated,
        cwnd_trace=tuple(cwnd_trace),
        rto_trace=tuple(rto_trace),
    )


def chunk_ranges(payload: bytes, mss: int) -> Iterable[tuple[int, int]]:
    """``(start, end)`` of each segment — the shape the CLI prints with ``--trace``.

    >>> list(chunk_ranges(b"x" * 250, 100))
    [(0, 100), (100, 200), (200, 250)]
    """
    for start in range(0, len(payload), mss):
        yield start, min(start + mss, len(payload))
