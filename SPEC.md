# Pneumatic Protocol Specification

```text
Title:        Pneumatic Protocol: Capsule-in-Tube Message Transport
Status:       Experimental simulation specification (informational)
Author:       GeltraxGT
Date:         December 2026
Repository:   GeltraxGT/pneumatic-protocol
```

## Status of This Memo

This document is written in the style of an RFC so that the model, its
rules, and its limits can be read precisely. **It is not an IETF
document.** It has no RFC number, it was not submitted to or reviewed
by the IETF, it is not on any standards track, and it must not be
cited as an Internet standard. The resemblance is editorial only.

This is a **simulation specification**. It describes a discrete-tick
model of pneumatic-tube message transport and a packet-switching
baseline, so the two can be benchmarked against each other on
identical demand. Nothing here is a claim about real pneumatic tubes,
real networks, or production messaging systems. Where this document
and the reference implementation disagree, the disagreement is a bug
in one of them; the contract in `CONTRACT.md` is binding on both.

Distribution of this memo is unlimited. The repository is MIT
licensed; see `LICENSE`.

## Abstract

Stations are connected by tube segments. A message travels whole,
sealed in a capsule that occupies each segment exclusively for the
entire traversal: no interleaving, no preemption, no fragmentation.
Capsules queue at stations; diverters at junctions route them toward
their destination; a segment can jam, sticking the capsule inside it
and forcing others to reroute or queue; and a shared air-pressure
budget means pushing many capsules at once slows all of them, so
parallelism has a physical cost. Contention is therefore physical,
not statistical.

This specification defines the capsule format, station and diverter
rules, the pressure model, blockage handling, four transport policies
(including the packet-switching baseline), the evaluation scenarios
and metrics, a mapping onto messaging-system concepts, abuse cases,
and the honest limits of the model. The benchmark harness
(`bench/bench.py`) and command-line interface (`bin/pneumatic`) are
specified in Sections 14 and 15.

## Table of Contents

1. Introduction
2. Terminology and Conventions
3. Architecture Overview
4. Capsule Format
5. Station Rules
6. Diverter Routing
7. Tube Segment Exclusivity
8. Air-Pressure Model
9. Blockage Handling
10. Transport Policies
11. Scenarios and Demand Generation
12. Metrics
13. Mapping to Messaging Systems
14. Benchmark Methodology
15. Command-Line Interface
16. Abuse and Security Considerations
17. Honest Limits and Non-Goals
18. Conformance and the Reference API
Appendix A. `bench/results.json` Schema
Appendix B. Glossary

## 1. Introduction

Pneumatic tube systems moved physical objects — letters, cash,
samples — through networks of tubes by air pressure. A capsule in a
tube excludes every other capsule from that tube. The interesting
property, and the reason to model it, is that this exclusion is
*physical*: a segment is either carrying your capsule or it is not,
and no amount of statistical multiplexing changes that.

Modern messaging usually assumes the opposite: messages are split,
interleaved, and statistically multiplexed, and whole-message latency
is whatever the slowest piece makes it. This project puts the two
models on identical seeded demand and measures them against each
other, publishing whichever way the numbers fall.

Expectations to test, not assume:

- Pneumatic transport should win on latency predictability and on
  whole-message atomicity at light load: there is no reassembly tail
  because there is no reassembly.
- Packet switching should win on throughput under contention and
  degrade more gracefully around blockages, while exclusive tubes
  head-of-line block behind a single slow or stuck capsule.

If the benchmark contradicts either expectation, the benchmark is the
result and this paragraph is wrong. Section 14 exists to make that
checkable.

## 2. Terminology and Conventions

The key words MUST, MUST NOT, SHOULD, SHOULD NOT, and MAY in this
document are used in their usual specification sense (a requirement,
a prohibition, a recommendation, a discouragement, and an option).
They are borrowed vocabulary, not a claim of IETF process; see
"Status of This Memo".

- **Station**: a node where capsules originate, terminate, queue, and
  transfer between segments.
- **Tube segment** (or **segment**): a directed connection between
  two stations with a travel time in ticks. A segment carries at most
  one capsule at a time under the pneumatic policies.
- **Capsule**: one whole message in transit. Indivisible.
- **Diverter**: the routing decision at a station/junction that
  chooses a capsule's next segment toward its destination.
- **Blockage** (or **jam**): a window during which a segment cannot
  be traversed. A capsule inside a jammed segment is **stuck**.
- **Pressure**: the shared air-pressure budget. Concurrent capsules
  draw on it and slow each other down.
- **Tick**: the discrete time step of the simulation. All latencies
  are in ticks. A tick is not a second and maps to no physical unit.
- **Demand**: the set of messages to transport in a run — arrival
  tick, source, destination, size, and class — generated from a seed
  before any policy runs (Section 11).
- **Policy**: a complete set of transport rules (Section 10).

## 3. Architecture Overview

```text
                 segment (exclusive, travel ticks)
   Station A =============================== Station B
      |  queue: [capsule][capsule][...]          |
      |                                          |
      +=========== Station C ====================+
                     diverter at each station chooses
                     the next segment per capsule
```

A network is a graph of stations joined by segments, each segment
with a travel time in ticks. A capsule spawns at its source station
at its arrival tick, queues for a segment, traverses segments one at
a time (queuing again at each intermediate station), and is delivered
when it arrives at its destination station. Diverters choose the next
segment at each hop. Blockages remove segments temporarily. Pressure
couples all concurrent traversals.

The topology, segment travel times, pressure parameters, and blockage
parameters are configuration (the reference implementation exposes
them as `NetworkConfig` / `default_config()`), not constants of this
specification. What this specification fixes is the *rules*; the
numbers are recorded with the implementation so runs are reproducible.

## 4. Capsule Format

A capsule is a whole message. Under the pneumatic policies a capsule
MUST NOT be fragmented, interleaved with another capsule on a
segment, or preempted mid-segment. Delivery is atomic: the
destination receives the entire message at one tick, or not at all.

A capsule carries at least the following fields (names are the
reference implementation's; the concepts are normative):

| Field          | Meaning                                                        |
| -------------- | -------------------------------------------------------------- |
| `id`           | Unique identifier within a run.                                |
| `src`          | Origin station.                                                |
| `dst`          | Destination station.                                           |
| `arrival_tick` | Tick at which the message entered the system (spawned).        |
| `size`         | Message size class/magnitude. Larger capsules are slower or costlier to move; they are never split to make them cheaper. |
| `priority`     | Class: `urgent` or `bulk` (used by the priority policies and the `mixed` scenario). |
| `state`        | `queued`, `in_transit`, `stuck`, or `delivered`.               |
| `queue_since`  | Tick the capsule entered its current station queue (for wait accounting). |
| `delivered_tick` | Tick of delivery, once delivered.                            |

Rules:

- **Oversize capsules.** A capsule larger than the configured maximum
  MUST be rejected at admission or counted as undelivered; it MUST
  NOT be silently truncated or split under a pneumatic policy. (The
  packet baseline exists precisely to show the splitting trade-off.)
- **No silent loss.** Every spawned capsule is eventually either
  delivered or counted undelivered at the tick cap (Section 11). A
  capsule MUST NOT disappear from accounting.
- **Payload.** The model transports opaque messages. Payload content,
  encoding, and encryption are out of scope (Section 17).

## 5. Station Rules

- Each station maintains a queue of capsules waiting for their next
  segment. Under `pneumatic`, the queue is FIFO. Under
  `pneumatic_priority`, urgent capsules jump the queue, subject to
  aging (Section 10.2).
- A capsule may enter a segment only when the segment is free
  (Section 7) and not blocked (Section 9). Otherwise it waits at the
  station; waiting time accumulates into `mean_queue_wait`.
- **Head-of-line blocking is a feature of the model, not a bug.** If
  the capsule at the head of a queue waits for a busy or jammed
  segment, capsules behind it wait too, even if their own next
  segment is free, unless the policy's queue discipline says
  otherwise. This is the physical cost the benchmark is measuring.
- Admission: a station MAY apply a queue bound in configuration. If
  it does, refused capsules MUST be counted (as undelivered), never
  silently dropped.

## 6. Diverter Routing

- At each station, the diverter chooses the capsule's next segment by
  shortest path (by total travel ticks) from the current station to
  the destination, over segments that are not currently blocked.
  Ties MUST be broken deterministically (for example by station
  identifier) so runs are reproducible per seed.
- Routing is recomputed when a segment blocks or unblocks, and is
  always computed from the capsule's *current* station. A capsule
  MUST NOT be rerouted mid-segment; it finishes (or is stuck in) the
  segment it is in.
- Each change of a capsule's planned route caused by a blockage
  counts as one **reroute** in the metrics.
- If no path exists (all routes blocked), the capsule queues at its
  current station until a path opens or the tick cap ends the run.
  It MUST NOT loop: routing decisions are per-hop shortest paths, and
  an implementation SHOULD bound hops so a pathological topology
  terminates with the capsule counted undelivered rather than
  spinning forever.
- Diverters are trusted in the simulation. Spoofed or malicious
  routing control is an abuse case, discussed in Section 16, not
  modelled behaviour.

## 7. Tube Segment Exclusivity

- A segment carries **at most one capsule at a time** under the
  pneumatic policies, for the capsule's whole traversal. There is no
  interleaving and no preemption: a capsule that enters a segment
  owns it until it arrives (or the segment jams, Section 9).
- Traversal takes the segment's travel ticks, adjusted by capsule
  size and by the pressure model (Section 8). The exact adjustment
  is implementation configuration; the exclusivity is not.
- **Segment utilisation** is the fraction of simulated ticks a
  segment was occupied, reported per segment or averaged, as
  `segment_utilisation`. High utilisation with high queue wait is
  the signature of physical contention; the packet baseline's
  utilisation is statistical and is not directly comparable
  tick-for-tick (Section 13).

## 8. Air-Pressure Model

All capsules in transit draw on one shared air-pressure budget.
Pushing many capsules at once drops the pressure and slows every
capsule in transit: parallelism has a physical cost, and the network
cannot be scaled by simply admitting more capsules.

Normative properties of the model (the exact curve is configuration):

- The pressure factor is a monotonic non-increasing function of the
  number of capsules concurrently in transit: more concurrency never
  makes an individual traversal faster.
- The factor is bounded below by a positive floor, so every capsule
  in an unblocked segment keeps making progress; pressure alone MUST
  NOT deadlock the network.
- Pressure applies to traversal speed, not to queueing: a queued
  capsule consumes no pressure until it enters a segment.
- The packet baseline has its own shared-bandwidth coupling
  (Section 10.3); the two couplings are analogous, not identical,
  and the benchmark reports outcomes, not internal factors.

An implementation MUST document its pressure curve and parameters
alongside its configuration, because results are only interpretable
relative to them. A curve chosen to make either model win would be
visible there, which is the point.

## 9. Blockage Handling

- A segment may jam for a window of ticks (probability and duration
  are scenario/configuration parameters; the `blockage` scenario is
  jam-prone).
- A capsule inside a segment when it jams is **stuck** for the jam
  window: it keeps occupying the segment, its latency keeps accruing,
  and the event is counted in `stuck_capsules` and `blocked_ticks`.
  It is not lost and not teleported out.
- Capsules not yet in the jammed segment reroute around it if a path
  exists (Section 6), or queue at their station if none does.
- When the jam clears, the stuck capsule resumes and the segment
  reopens; diverters recompute routes.
- Under the packet baseline, a blockage drops or reroutes packets;
  lost packets are retransmitted and counted in `retransmissions`.
  Packet loss is only ever a counted retransmission, never silent
  message loss (Section 4's no-silent-loss rule applies to every
  policy).

## 10. Transport Policies

All policies run on identical demand (Section 11). They differ only
in transport rules.

### 10.1 `pneumatic`

Exclusive segments (Section 7), FIFO station queues (Section 5),
diverter shortest-path routing (Section 6), pressure coupling
(Section 8), blockage behaviour as in Section 9. Whole-message
atomic delivery.

### 10.2 `pneumatic_priority`

As `pneumatic`, except urgent capsules jump station queues ahead of
bulk capsules. Aging MUST apply: a bulk capsule's effective priority
rises with waiting time so bulk traffic cannot starve forever. The
aging rate is configuration and MUST be documented; a priority policy
without aging is non-conformant, because starvation would make its
latency numbers meaningless for the starved class.

### 10.3 `packet` (baseline)

Packet switching, modelled at the same tick abstraction:

- Messages are split into packets. Segments share bandwidth
  statistically: many packets may be in flight on a segment, each
  slowed by sharing rather than excluded by occupancy.
- Each packet carries per-packet overhead (header/processing cost),
  so splitting is not free, especially for small messages.
- A message is delivered only when its slowest packet arrives and
  reassembly completes; the reassembly tail is part of its latency.
- Blockages drop or reroute packets; lost packets are retransmitted
  and counted. Delivery remains whole-message and no-silent-loss.

This baseline is a stylised model of statistical multiplexing, not
TCP/IP: no congestion control, no flow control, no real headers.
Section 17 is explicit about what that forbids concluding.

### 10.4 `packet_priority` (optional ablation)

Packet switching with priority queueing, if the implementation
provides it cleanly. It exists to separate "priority helps" from
"exclusivity helps". The benchmark includes it only when the core
advertises it or it is explicitly requested.

## 11. Scenarios and Demand Generation

Demand is generated first, from a seed, and then run under each
policy: same messages, same sources and destinations, same sizes,
same arrival ticks. A policy comparison on different demand is
invalid and the harness is built to prevent it (same seed list for
every policy within a scenario).

Scenarios (qualitative definitions; exact parameters are core
configuration):

| Scenario     | Demand character                                             |
| ------------ | ------------------------------------------------------------ |
| `light`      | Sparse arrivals; segments mostly idle.                       |
| `steady`     | Sustained moderate load.                                     |
| `contention` | A hot station pair: many capsules want the same segments.    |
| `burst`      | Arrivals concentrated in bursts, then quiet.                 |
| `blockage`   | Jam-prone segments; rerouting and stuck capsules dominate.   |
| `mixed`      | Urgent small messages mixed with bulk large ones.            |

Rules:

- **Determinism.** A run is deterministic per (policy, scenario,
  seed): repeating it reproduces the same metrics exactly.
- **Termination.** Every run has a tick cap. Capsules unfinished at
  the cap are counted `undelivered`; the run MUST terminate and MUST
  NOT silently drop them.
- **Identical demand.** For a given (scenario, seed), every policy
  faces the same demand. Randomness inside a policy (for example
  which segment jams) is seeded so runs are reproducible, and
  blockage draws SHOULD be matched across policies where the model
  allows, so differences are attributable to policy, not luck.

## 12. Metrics

`simulate` returns a dict with at least these keys. Latency is
`delivered_tick - arrival_tick`, in ticks, over delivered capsules.

| Metric                 | Definition                                                   |
| ---------------------- | ------------------------------------------------------------ |
| `spawned`              | Messages in the demand for this run.                         |
| `delivered`            | Messages delivered by the tick cap.                          |
| `undelivered`          | `spawned - delivered`; unfinished at the cap, never dropped silently. |
| `mean_latency`         | Mean latency over delivered messages. Undefined if none delivered (see below). |
| `p95_latency`          | 95th-percentile latency over delivered messages.             |
| `max_latency`          | Worst delivered latency; the tail the mean hides.            |
| `throughput_per_tick`  | Delivered messages divided by ticks simulated.               |
| `mean_queue_wait`      | Mean ticks spent queued at stations (pneumatic) or waiting for service (packet). |
| `blocked_ticks`        | Total ticks segments spent jammed (or capsule-ticks stuck, as documented by the implementation). |
| `stuck_capsules`       | Capsules caught inside a segment when it jammed.             |
| `reroutes`             | Route recomputations caused by blockages.                    |
| `retransmissions`      | Packet policy only: lost packets retransmitted. Pneumatic policies report 0 or omit it; the harness records omission as missing, not zero. |
| `jain_fairness`        | Jain's fairness index over stations/classes, in (0, 1]; 1 is perfectly fair. The grouping MUST be documented by the implementation. |
| `segment_utilisation`  | Fraction of ticks segments were occupied, per segment or averaged. |

Undefined values: if nothing was delivered, latency statistics are
undefined. An implementation SHOULD report them as `null` rather
than 0; regardless, the benchmark harness excludes zero-delivery runs
from latency aggregates and records how many runs contributed (`n`),
because averaging in a fabricated 0 would flatter a policy that
delivered nothing. Missing metrics are recorded as missing in
`bench/results.json`, never replaced with zeros.

## 13. Mapping to Messaging Systems

The model is an analogy for messaging infrastructure. The mapping
the project intends:

| Pneumatic model   | Messaging analogue                                             |
| ----------------- | -------------------------------------------------------------- |
| Tube segment      | Exclusive channel/connection: one in-flight message at a time (a single-threaded consumer, a serialised connection, a lock-held critical section). |
| Capsule           | Whole message: atomic delivery, no partial reads, no reassembly. |
| Station queue     | Broker/consumer queue; FIFO or priority-with-aging discipline. |
| Diverter          | Router / routing decision at a broker or gateway.              |
| Blockage / jam    | Head-of-line blocking, a stuck consumer, a network partition on one link. |
| Stuck capsule     | The in-flight message trapped in the failing component; its latency accrues and it blocks the channel behind it. |
| Air pressure      | Shared resource coupling: CPU, connection pool, bandwidth — admitting more concurrency slows everything already running. |
| Packet baseline   | Split/interleaved transfer with per-chunk overhead and reassembly waiting on the slowest chunk. |
| Reroute           | Failover to an alternate route/broker when a link is down.     |
| Retransmission    | Retry after loss; counted, because retries are load.           |

Where the analogy breaks: real channels rarely exclude as absolutely
as a tube; real packets are not slowed by a single global pressure;
real routers do not recompute global shortest paths per message; and
real systems have flow control, backpressure signals, and persistence
that this model omits. The mapping is for intuition about
*exclusivity vs statistical sharing*, not a design recommendation.

## 14. Benchmark Methodology

The harness is `bench/bench.py` (also reachable as
`bin/pneumatic bench`).

- It runs **all policies x all scenarios x at least 5 seeds**
  (default seeds 42-46), using the same seed list for every policy
  within a scenario, and writes `bench/results.json`.
- The results file contains the raw per-seed metrics for every cell
  plus aggregates (mean, sample standard deviation, min, max, and
  contributing run count `n`) per metric. Raw runs are retained so
  aggregates can be audited and recomputed. The schema is Appendix A.
- **Refusal rule.** If the simulation core is absent or does not
  expose the contract API, the harness MUST refuse: exit code 2, an
  explanatory message, and **no results file written**. Fabricating
  or placeholder-filling benchmark output is the one unforgivable
  failure mode of a benchmark, so it is structurally prevented: the
  file is written only after every run has succeeded, atomically
  (temporary file, then rename). A pre-existing results file is left
  untouched on refusal or failure, and the message says it was not
  regenerated.
- Fewer than 5 seeds MAY be requested for a smoke run; the harness
  warns on stderr and records the warning inside the results file.
  Such a file must not be presented as the official benchmark.
- `bench/results.json` is generated during integration against the
  merged core. It is not committed by the slice that writes the
  harness, because at that point there is nothing honest to put in it.

## 15. Command-Line Interface

`bin/pneumatic` provides three subcommands, run from a repository
checkout:

```text
bin/pneumatic demo [--scenario S] [--seed N] [--ticks N] [--json]
bin/pneumatic bench [--seeds N,N,...] [--policies P,P,...]
                    [--scenarios S,S,...] [--ticks N] [--out PATH]
bin/pneumatic sim [--policy P] [--scenario S] [--seed N]
                  [--ticks N] [--json]
```

- `sim` runs one policy/scenario (defaults: `pneumatic`,
  `contention`, seed 42) and prints its metrics as a table or JSON.
- `demo` runs `pneumatic` vs `packet` on one scenario/seed and
  compares them in plain words, with the explicit caveat that one
  seeded run is an illustration, not a conclusion.
- `bench` delegates to `bench/bench.py` (Section 14).
- `--ticks` is passed to the core only when given; otherwise the
  core's own default applies.

Exit codes, shared by the CLI and the harness:

| Code | Meaning                                                              |
| ---- | -------------------------------------------------------------------- |
| 0    | Success.                                                             |
| 2    | Refusal: usage error, or the core is absent/incomplete. Nothing is fabricated. |
| 1    | Runtime failure: the core raised, returned unusable metrics, or output could not be written. |

## 16. Abuse and Security Considerations

The simulation has no authentication, no adversarial actors, and no
real network. This section records what would matter if the model
were a real system, and which of those the model can even express.

- **Capsule flooding.** A station (or tenant) spawning capsules
  without limit fills queues and drains shared pressure, degrading
  everyone. Mitigations in a real system: per-source admission
  quotas, queue bounds with counted refusal (Section 5), and
  pressure-aware admission control. In the model, flooding is
  expressible as demand; the `contention` and `burst` scenarios are
  its benign cousins.
- **Oversize capsules.** A capsule too large for the tubes blocks a
  segment for an extreme traversal or cannot be admitted at all.
  Section 4 requires rejection/counting, never truncation. A real
  system additionally caps size at the API boundary, before queueing.
- **Diverter spoofing.** If routing control could be forged, capsules
  could be misrouted, looped, or sent through a jammed segment
  deliberately. The simulation trusts diverters (Section 6); a real
  system must authenticate routing updates and bound hops. This is
  unmodelled and must not be read as "routing is safe".
- **Jam denial of service.** Deliberately blocking a segment sticks
  the capsule inside and forces reroutes or queues everywhere
  upstream; exclusivity amplifies a single jam into head-of-line
  blocking. Mitigations: alternate paths (rerouting), jam detection
  and segment isolation, and queue bounds so upstream memory is not
  the next failure. The `blockage` scenario measures the benign,
  random version of this.
- **Priority abuse.** If every sender marks capsules urgent, priority
  is meaningless and bulk starves. Aging (Section 10.2) bounds the
  damage; a real system also quotas the urgent class.
- **Pressure exhaustion.** Admitting concurrency past the pressure
  floor's useful range slows all traversals toward the floor —
  a self-inflicted denial of service. Admission control, not more
  capsules, is the fix the model points at.

No credentials, personal data, or payload content exist in this
system; there is nothing to leak. Benchmark output contains only
simulation metrics.

## 17. Honest Limits and Non-Goals

- **Simulation only.** Ticks are not seconds, segments are not
  metres, pressure is not pascals. No result here predicts a real
  pneumatic system, a real network, or a production broker.
- **Stylised physics.** The pressure curve, blockage process, and
  size costs are chosen modelling parameters (Section 8), not
  measured physics. Different defensible parameters can move the
  numbers; that is why they must be documented with the code.
- **Stylised baseline.** The `packet` policy is statistical
  multiplexing in miniature: no congestion/flow control, no real
  header formats, no loss model beyond blockage retransmission.
  Beating or losing to it says something about exclusivity vs
  sharing at this abstraction, and nothing about TCP, QUIC, Kafka,
  or any named system.
- **Small, fixed topology.** Results are relative to the configured
  station graph. A topology with more alternate paths flatters
  rerouting; a line topology forbids it. Generalising beyond the
  tested graph is not supported.
- **No failure of stations, no persistence, no ordering guarantees**
  beyond what queue discipline implies, no exactly-once semantics,
  no payload handling. A crashed station, a durable log, and
  duplicate delivery are real messaging problems this model does not
  touch.
- **Demand is synthetic.** Seeded scenario demand is reproducible,
  which is its virtue, and invented, which is its limit. Real arrival
  processes are burstier and more correlated than most generators.
- **Losses are published.** If pneumatic transport loses on
  throughput under contention and head-of-line blocks around jams —
  as Section 1 expects — the README and results say so. A benchmark
  that only reports wins is marketing.

Non-goals: a wire protocol, interoperability with anything, a
production transport, and any IETF process (see Status of This Memo).

## 18. Conformance and the Reference API

A conforming core (Slice A) provides, in the `pneumatic` package
(`pneumatic/__init__.py`, `pneumatic/sim.py`, or
`pneumatic/core.py`):

- `Message`/`Capsule` dataclass, `NetworkConfig`, `default_config()`.
- `simulate(policy, scenario, seed=42, ticks=...) -> dict` returning
  the metrics of Section 12, deterministic per (policy, scenario,
  seed), on demand generated identically across policies.
- `SCENARIOS`: `light`, `steady`, `contention`, `burst`, `blockage`,
  `mixed`.
- Optionally `POLICIES` (or `SUPPORTED_POLICIES`) advertising the
  policy names it supports, including `packet_priority` if present.
  Without it, the harness benchmarks the three required policies.

The harness and CLI locate `simulate` and `SCENARIOS` in that order
of preference — package surface, then `pneumatic.sim`, then
`pneumatic.core` — and refuse (exit 2) if neither is found, per
Section 14. Python standard library only, throughout.

## Appendix A. `bench/results.json` Schema

Schema version 1. Values below are placeholders describing types,
**not measured data**; a real file is generated only by running the
harness against the merged core (Section 14).

```json
{
  "schema_version": 1,
  "generated_by": "bench/bench.py",
  "generated_at": "<ISO-8601 UTC timestamp>",
  "simulation_only": true,
  "core_source": "<module the core was loaded from>",
  "policies": ["<policy>", "..."],
  "scenarios": ["<scenario>", "..."],
  "seeds": [42, 43, 44, 45, 46],
  "seed_count": 5,
  "ticks": null,
  "run_count": "<policies x scenarios x seeds>",
  "missing_expected_scenarios": [],
  "missing_metrics": {},
  "notes": ["<methodology and warning notes>"],
  "results": {
    "<policy>": {
      "<scenario>": {
        "runs": [
          {"seed": 42, "metrics": {"<metric>": "<number>"}}
        ],
        "aggregate": {
          "<metric>": {
            "mean": "<number>", "stdev": "<number>",
            "min": "<number>", "max": "<number>", "n": 5
          }
        }
      }
    }
  }
}
```

Notes on the schema:

- `ticks` is `null` when the core's default tick cap was used.
- A metric whose per-run value is a dict of numbers (for example
  per-segment `segment_utilisation`) aggregates per sub-key, with the
  same mean/stdev/min/max/n shape at each sub-key.
- `missing_metrics` maps policy -> scenario -> metric names the core
  omitted; omitted values are never replaced with zeros.
- Latency aggregates may have `n` smaller than `seed_count` when some
  runs delivered nothing (Section 12).

## Appendix B. Glossary

- **Aging**: raising a queued capsule's effective priority with wait
  time, so priority queueing cannot starve bulk traffic forever.
- **Atomic delivery**: the whole message arrives at one tick or not
  at all; no partial delivery, no reassembly.
- **Head-of-line blocking**: everything behind a blocked capsule
  waits, even if its own path is clear.
- **Jain's fairness index**: `(sum x)^2 / (n * sum x^2)` over the
  chosen grouping; 1 is perfectly equal, lower is less fair.
- **Reassembly tail**: packet-policy latency set by the slowest
  packet of a message, however fast the rest arrived.
- **Statistical multiplexing**: sharing a segment among many packets
  by interleaving, so contention is averaged rather than exclusive.

## References

- `CONTRACT.md` in this repository — the binding slice contract this
  specification implements (Slice B).
- `bench/bench.py`, `bin/pneumatic` — the harness and CLI specified
  in Sections 14-15.
- Historical pneumatic tube systems (general background only; no
  claim in this document depends on their engineering details).
- RFC 2119 / RFC 8174 — origin of the MUST/SHOULD/MAY vocabulary
  borrowed in Section 2. Cited for terminology only; this document
  is not an IETF publication and claims no RFC status.
