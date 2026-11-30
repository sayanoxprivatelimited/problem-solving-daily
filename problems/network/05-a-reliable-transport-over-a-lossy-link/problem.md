---
title: A reliable transport over a lossy link
category: network
level: hard
concepts: sliding window, RTO backoff, fast retransmit, congestion control, deterministic simulation
status: solved
---

# A reliable transport over a lossy link

## Context

A nightly job copies 40 GB of Parquet files between two regions over a link that loses
about 1% of packets. The first version of the tool used a hand-rolled protocol: send a
chunk, wait for an ACK, send the next one. It is correct, it is easy to read, and it took
**eleven hours** — because one chunk in flight per round trip turns a 200 ms path into a
throughput of ~40 KB/s, and every dropped packet stalled it for a full timeout.

The "obvious" fix is worse. Send everything at once and the receiver's buffer overflows,
the router queues overflow, and now the loss rate is 30% instead of 1% — congestion
collapse, caused by the fix. Somewhere between "one packet at a time" and "all of them
at once" there is a number, and the number has to be discovered from the network's own
behaviour. That is the whole of TCP's reliability machinery:

- **sequence numbers + cumulative ACKs** — a receiver says "I have everything before N",
  which is enough to detect a hole and cheap enough to say often;
- **a timer that doubles** — a timeout means "nothing is moving", so wait longer next time;
- **fast retransmit** — three duplicate ACKs mean "packets *are* arriving, just not this
  one", so resend immediately instead of waiting out a timer that is now wrong;
- **congestion control** — grow the window while it works (slow start, then additive
  increase), halve it when it does not (multiplicative decrease), never above a cap.

This problem is a **deterministic simulation** of that machinery: no sockets, no
wall-clock, a seeded link that drops, delays, duplicates and reorders. Every run replays
tick for tick, which is the only way to write a test for "the packet that was lost was
recovered by fast retransmit and not by a timeout".

## Input / Output

```
input  -> payload: bytes, mss, link config (delay, jitter, drop, duplicate), seed,
          rto, congestion cap, receiver window, initial cwnd, a drop plan
output -> Result(payload, completed, ticks, segments, retransmissions, timeouts,
                 fast_retransmits, duplicate_acks, dropped, duplicated,
                 cwnd_trace, rto_trace)
```

The CLI runs one transfer and prints a JSON summary; `--trace` adds `tick,cwnd,rto` rows:

```console
$ python -m solution.cli --bytes 2000 --seed 7 --drop 0.2 --delay 3
{"bytes_delivered": 2000, "bytes_sent": 2000, "completed": true, "duplicate_acks": 6,
 "dropped_by_link": 9, "duplicated_by_link": 0, "fast_retransmits": 0, "intact": true,
 "retransmissions": 10, "segments": 20, "throughput": 8.1967, "ticks": 244, "timeouts": 9}
```

## Requirements

| # | Requirement | Why it matters |
|---|-------------|----------------|
| 1 | The receiver delivers bytes **in order, exactly once**, under any combination of loss, duplication, delay and reordering. | This is the only property the caller cares about; everything else is how you pay for it. |
| 2 | Sequence numbers are per segment; ACKs are **cumulative** (`next expected`), never per-packet. | Cumulative ACKs are what make a lost ACK harmless: the next one carries the same information. |
| 3 | Out-of-order segments are buffered up to the receiver window and released when the hole fills. | Without buffering, one loss costs a full retransmission of everything after it. |
| 4 | A segment beyond the receiver window is dropped, not buffered. | An unbounded buffer is a memory attack; real receivers advertise a window for this reason. |
| 5 | The sender keeps at most `min(cwnd, rwnd, cap)` segments in flight. | This *is* the flow-control and congestion-control decision, in one expression. |
| 6 | A timer fires `rto` ticks after the last acknowledged progress; on timeout, resend the oldest unacked segment and **double** the timer (capped). | "Wait longer next time" is the correct response to silence. |
| 7 | Three duplicate ACKs trigger an immediate retransmission (fast retransmit) and halve the window. | Waiting out a timer that is too long for a working link is the difference between 40 KB/s and 4 MB/s. |
| 8 | A retransmission is marked as such, and a duplicate of data already delivered is ACKed again rather than delivered twice. | The stream's exactness must not depend on the network's exactness. |
| 9 | Slow start grows the window by the number of segments acknowledged while `cwnd < ssthresh`; beyond it, additive increase (`+1/cwnd` per ACK); a loss sets `ssthresh = max(2, cwnd/2)`. | Exponential probing, then a cautious crawl, is the algorithm that made the internet survive. |
| 10 | The window never exceeds the cap and never drops below 1. | A window of 0 is a deadlock; an uncapped window is the collapse in the context section. |
| 11 | The simulation is **deterministic**: the same seed produces an identical `Result`, including the traces. | A test that cannot replay a failure is a rumour. |
| 12 | A link that never delivers is reported as `completed=False` after `max_ticks`, not as an infinite loop. | "It hung" is not a diagnosis. |
| 13 | `drop_plan={seq: n}` drops the next `n` transmissions of one segment, so a test can name the failure instead of hunting seeds. | Specific failures deserve specific tests. |
| 14 | The CLI exits `0` when the payload arrived, `1` when it did not, `2` on bad input. | A script wrapping the job needs to tell "the link ate it" from "you typed `--drop 2`". |
| 15 | 68 unit tests and 10 doctests pass, covering loss, duplication, reordering, timer backoff, fast retransmit, determinism and the CLI. | The recovery paths are the deliverable, not the happy path. |

## Constraints & acceptance criteria

- Standard library only; no sockets, no threads, no wall-clock. Time is an integer tick.
- Memory is bounded by the windows, not by the payload: the sender holds one chunk list,
  the receiver a bounded buffer, the link a heap of in-flight packets.
- A transfer of 5,000 bytes with a 5-tick delay and an initial window of 16 must finish in
  clearly fewer ticks than the same transfer with an initial window of 1 (asserted).
- Loss must be *survivable*: for seeds 1–5, 11 and 42 at 20% loss with jitter, the payload
  must arrive intact.

## Assumptions (write them down — real problems are under-specified)

- Time is discrete, one tick per loop, and a packet scheduled at `now` arrives at
  `now + delay + rand(0, jitter)`. Real links are continuous; the simulation only has to
  be faithful in the properties it is used to test.
- The RTO is not measured from RTT samples (no Jacobson/Karels), it is configured and then
  doubled on loss, reset on progress. That is deliberate: RTT estimation is a separate
  problem, and mixing it in would hide the recovery logic this problem is about.
- ACKs are cumulative only — no SACK. A SACK extension would make recovery cheaper and is
  a stretch goal.
- The congestion cap stands in for `ssthresh`-style limits of real stacks; it is a
  configuration parameter so tests can pin it.

## How to run

```bash
cd problems/network/05-a-reliable-transport-over-a-lossy-link
python -m unittest discover -s tests -t .

python -m solution.cli --bytes 5000 --seed 7 --drop 0.1 --delay 5 --trace | head -3
python -m solution.cli --bytes 1500 --delay 5 --initial-cwnd 8 --trace 2>&1 >/dev/null | head -5
python -m solution.cli --bytes 300 --drop 1 --max-ticks 200 ; echo "exit: $?"
```

The second command prints the congestion window climbing during slow start and dropping
when the timer fires — the shape of the algorithm, in a CSV.

## Stretch goals

- **SACK**: acknowledge ranges, so a single loss does not force a retransmission of
  everything behind it.
- **RTT estimation**: instead of a configured timer, sample the RTT and set
  `rto = srtt + 4 * rttvar`, with Karn's rule for retransmitted segments.
- **CUBIC or BBR**: swap the congestion controller behind an interface and compare
  throughput and fairness on the same trace. The interesting question is not "which is
  faster" but "which is fairer when three flows share a bottleneck".
- **A bottleneck queue**: model a router with a finite buffer and a service rate; the loss
  rate then becomes a *consequence* of the send rate, which is what makes congestion
  collapse appear instead of being assumed.
- **Multipath**: two links with different delays and loss rates, and the scheduler that
  decides which packet goes where.
