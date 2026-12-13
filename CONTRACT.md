# Pneumatic Protocol — binding contract

Tube transport for messages: capsules in tubes, air-pressure routing,
diverters, tube blockages, station queues, physical exclusivity — a tube
segment carries one capsule at a time, so contention is physical, not
statistical. Simulation only; labelled everywhere. Python stdlib only.
No credentials, no backdating. GeltraxGT only.

## Model (Slice A owns `pneumatic/core.py`, `pneumatic/sim.py`, `pneumatic/__init__.py`)
Stations (nodes) connected by tube segments (edges) with travel ticks.
A capsule is a whole message: indivisible, occupies its segment exclusively
for the whole traversal (no interleaving, no preemption), queues at stations.
Diverters route capsules at junctions toward destination (shortest path,
recomputed when a segment blocks). Blockages: a segment randomly jams for a
window; capsules in it are stuck (counted), others reroute or queue.
Air pressure: shared budget — pushing many capsules at once slows all
(pressure drops), so parallelism has a physical cost.

Policies compared on identical seeded demand (same messages, src/dst, sizes):
- `pneumatic`: exclusive segments, station FIFO queues, diverter routing,
  pressure coupling.
- `pneumatic_priority`: same, urgent capsules jump station queues (aging so
  bulk cannot starve forever).
- `packet`: packet switching baseline — messages split into packets,
  segments share bandwidth statistically, per-packet overhead, reassembly
  waits for the slowest packet; blockage drops/reroutes packets, lost
  packets retransmitted (counted).
- `packet_priority` optional ablation if clean.

API:
- `Message`/`Capsule` dataclass; `NetworkConfig`; `default_config()`.
- `simulate(policy, scenario, seed=42, ticks=...) -> dict` metrics:
  spawned, delivered, undelivered, mean_latency, p95_latency, max_latency,
  throughput_per_tick, mean_queue_wait, blocked_ticks / stuck_capsules,
  reroutes, retransmissions (packet), jain_fairness over stations/classes,
  segment_utilisation. Latency = delivery - arrival, ticks.
- `SCENARIOS`: light, steady, contention (hot station pair), burst,
  blockage (jam-prone), mixed (urgent small + bulk large).
- Deterministic per (policy, scenario, seed). Identical demand across
  policies (generate demand first, then run). Terminate: tick cap,
  unfinished counted, never silently dropped (packet loss only as counted
  retransmission).

Honest expectations to test, not assume: pneumatic should win latency
predictability / no reassembly tail at light load and for whole-message
atomicity; packet switching should win throughput under contention and
degrade gracefully around blockages, while exclusive tubes head-of-line
block. Publish whichever way it falls.

## Slice B: `SPEC.md`, `bench/bench.py`, `bin/pneumatic`
RFC-style SPEC (explicitly not IETF): capsule format, station/diverter
rules, pressure model, blockage handling, mapping to messaging systems
(tube=exclusive channel/connection, capsule=whole message, diverter=
router, blockage=head-of-line/partition, pressure=shared resource coupling),
abuse (capsule flooding, oversize capsules, diverter spoofing, jam DoS),
honest limits. Bench: all policies x scenarios, >=5 seeds, writes
`bench/results.json`; refuses (exit 2, no fabricated file) if core absent.
Do NOT commit results.json in slice B; integration generates it.
CLI `bin/pneumatic demo|bench|sim [--policy P] [--scenario S]`, exit 0/2/1.

## Slice C: `web/` demo + root `index.html` redirect
Pneumatic tubes between stations, capsules travelling exclusively, diverter
flips, a blockage jam, station queues; policy toggle (pneumatic vs packet)
and scenario controls (contention, blockage) on identical demand; counters
in words (delivered, latency, queue, stuck), status not colour alone,
loading state, keyboard + reduced-motion, zero external resources, honestly
labelled in-browser simulation mirroring core rules.

## Integration
Real benchmark vs merged core, screenshots/GIF (headless Chromium, unique
port; ffmpeg), full README with honest losses, exec-bit fix if API push
drops it, fresh-clone tests, CI green on final main, Pages 200 by curl.
