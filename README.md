# Pneumatic Protocol

What if messages travelled like bank canisters — whole, sealed in capsules,
one capsule per tube segment, diverters at junctions, a shared air-pressure
budget, and jams that stick a capsule fast while everything behind it queues?
This repo simulates that, and benchmarks it honestly against packet switching
on identical seeded demand.

**Simulation only.** Nothing here is a claim about real pneumatic tubes, real
networks, or production messaging. The constants are chosen, not measured
(see [Limits](#limits)).

- Live demo: https://geltraxgt.github.io/pneumatic-protocol/
- Repository: https://github.com/GeltraxGT/pneumatic-protocol
- Specification: [`SPEC.md`](SPEC.md) (RFC-style, explicitly not an IETF document)
- Binding model contract: [`CONTRACT.md`](CONTRACT.md)
- Raw benchmark data: [`bench/results.json`](bench/results.json)

![Blockage scenario in the web demo: a capsule stuck in the jammed Central–Echo segment, queues at stations, diverters routing around](docs/screenshots/demo.png)

![Capsules travelling the tube network, queues forming and a jam sticking a capsule](docs/screenshots/tubes.gif)

## The model

Stations are joined by tube segments with travel times in ticks. A capsule is
a whole message: indivisible, occupying its segment **exclusively** for the
entire traversal — no interleaving, no preemption, no fragmentation. Capsules
queue FIFO at stations; diverters route by shortest path and recompute when a
segment jams; a jam sticks the capsule inside it (counted) and forces others
to reroute or queue. All capsules in transit draw on one shared air-pressure
budget, so pushing many at once slows all of them: parallelism has a physical
cost, and contention is physical, not statistical.

Four policies run on the same generated demand (same messages, sources,
destinations, sizes, arrival ticks):

| Policy | Idea |
| --- | --- |
| `pneumatic` | Exclusive segments, station FIFO queues, diverter routing, pressure coupling |
| `pneumatic_priority` | Same, but urgent capsules jump station queues (aging so standard traffic cannot starve forever) |
| `packet` | Baseline: messages split into packets, segments share bandwidth statistically, per-packet overhead, reassembly waits for the slowest packet, jammed packets are dropped and retransmitted (counted) |
| `packet_priority` | Packet baseline with urgent packets served first |

Six scenarios: `light`, `steady`, `contention` (a hot station pair), `burst`,
`blockage` (jam-prone), `mixed` (urgent small + bulk large).

## Benchmark

Real output of `bench/bench.py`: 4 policies × 6 scenarios × 5 seeds
(42–46) = 120 runs, identical seeded demand per scenario across policies.
Mean latency / mean p95 latency, in ticks, averaged over the 5 seeds.
Full aggregates (stdev, min, max) and raw per-seed runs are in
[`bench/results.json`](bench/results.json).

| Scenario | pneumatic | pneumatic_priority | packet | packet_priority |
| --- | ---: | ---: | ---: | ---: |
| light | **8.5 / 12** | **8.5 / 12** | 10.3 / 16 | 10.3 / 16 |
| steady | **10.1 / 17** | **10.1 / 17** | 13.0 / 21 | 13.0 / 21 |
| contention | 198.5 / 484 | 197.9 / 485 | 70.9 / 160 | **69.9 / 163** |
| burst | 44.3 / 74 | 44.0 / 76 | **18.7 / 32** | **18.7 / 33** |
| blockage | 16.6 / 42 | **16.3 / 41** | 17.6 / 39 | 17.5 / 39 |
| mixed | 33.2 / 81 | 32.8 / 84 | 25.9 / 58 | **25.0 / 58** |

Every run delivered everything (0 undelivered in all 120 runs); the
differences are latency and where the waiting happens, not loss.

### Reading it honestly

- **Packets win where it matters most.** Under contention, packet switching's
  mean latency is 70.9 ticks against pneumatic's 198.5 — roughly 2.8× faster —
  and under burst it is 18.7 against 44.3, roughly 2.4× faster. Mixed traffic
  also goes to packets (25.9 vs 33.2). This is the physical-exclusivity cost:
  one capsule per segment means a hot segment serialises whole messages
  (mean queue wait under contention: 191.0 ticks pneumatic vs 57.1 packet),
  while packets statistically share the same segment. Head-of-line blocking
  is not a bug in the model; it is the model.
- **Pneumatic wins narrowly at low load.** In `light` (8.5 vs 10.3) and
  `steady` (10.1 vs 13.0) the whole-message capsule avoids per-packet
  overhead and the reassembly tail, and there is not enough contention for
  exclusivity to bite. These are ~20% wins in the regime where nothing is
  stressed — real, but the least interesting regime.
- **Blockage is close, and the tail disagrees with the mean.** Pneumatic has
  the lower mean (16.6 vs 17.6) but the worse p95 (42 vs 39). A jam sticks
  an average of 5.6 capsules per run in the pneumatic policies; packets
  instead drop and retransmit (16.2 retransmissions and 18.2 reroutes per
  run on average) and degrade more gracefully in the tail.
- **Priority trades, it does not create capacity.** Under contention,
  `pneumatic_priority` cuts urgent mean latency from 208.1 to 163.1 ticks
  while standard latency rises from 197.6 to 202.2 and overall mean barely
  moves (198.5 → 197.9). In `mixed`, urgent improves 24.7 → 20.0 at standard
  expense. The same trade exists for `packet_priority`, more cheaply.
  Priority decides *who waits*, not *how long the queue is*.
- **Pressure coupling is a second-order cost here.** Queueing for exclusive
  segments dominates; the shared-pressure slowdown matters mainly once many
  capsules are already in transit.

So: capsules are predictable and atomic when the tubes are empty, and a
liability the moment everyone wants the same tube. Packet switching's
statistical sharing is exactly the invention that fixes that, and this
simulation reproduces why.

## Run it

Python 3.10+, standard library only. No dependencies to install.

```sh
git clone https://github.com/GeltraxGT/pneumatic-protocol.git
cd pneumatic-protocol

./bin/pneumatic demo                                  # pneumatic vs packet, contention, seed 42
./bin/pneumatic sim --policy pneumatic --scenario blockage
./bin/pneumatic sim --policy packet --scenario contention
./bin/pneumatic bench                                 # 4 policies x 6 scenarios x 5 seeds -> bench/results.json
python3 -m unittest discover -s tests -v              # full test suite
```

The web demo is a single self-contained page (`web/index.html`, zero external
resources): serve the repo root with any static server, or use the
[live demo](https://geltraxgt.github.io/pneumatic-protocol/). It mirrors the
core rules in JavaScript at illustrative scale — same mechanics, smaller
numbers — so it shows *how* capsules, diverters and jams behave; it is not
byte-identical to the Python core and no benchmark number comes from it.

## Layout

| Path | What |
| --- | --- |
| `pneumatic/core.py`, `pneumatic/sim.py` | Simulation core: `simulate(policy, scenario, seed, ticks)`, `SCENARIOS`, `POLICIES` |
| `SPEC.md` | RFC-style specification of the capsule format, station/diverter rules, pressure and blockage models, abuse cases |
| `bench/bench.py`, `bench/results.json` | Benchmark harness (refuses, exit 2, rather than fabricate results if the core is absent) and its real output |
| `bin/pneumatic` | CLI: `demo`, `bench`, `sim [--policy P] [--scenario S]` |
| `web/index.html` | In-browser demo (policy/scenario controls, counters in words, keyboard + reduced-motion) |
| `tests/` | Unit tests for core, sim, SPEC/bench/CLI, and the demo page |
| `CONTRACT.md` | The binding contract the slices were built against |

## Limits

- **Simulation, chosen constants.** Topology, travel ticks, packet overhead,
  pressure curve, jam probability/duration and demand shapes are picked
  parameters (documented in `SPEC.md` / `NetworkConfig`), not measurements of
  any real tube or network. Different constants move the crossover points;
  the qualitative result — exclusivity loses under contention — is structural,
  but no number here transfers to a real system.
- **Ticks are not seconds** and map to no physical unit.
- **The packet baseline is a model too**: fixed packetisation, overhead and
  retransmission rules, no congestion control, no real routing protocol.
- **The web demo is illustrative**, not byte-identical to the Python core;
  benchmark claims come only from `bench/results.json`.
- Deterministic per (policy, scenario, seed); unfinished messages at the tick
  cap are counted as undelivered, never silently dropped. In the published
  benchmark none were undelivered.

MIT licensed; see [`LICENSE`](LICENSE).
