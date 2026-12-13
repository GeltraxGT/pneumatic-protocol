"""Tick engines for the Pneumatic Protocol simulation.

Simulation only; the model is documented in :mod:`pneumatic.core` and
``CONTRACT.md``.  Four policies run on identical seeded demand and an
identical seeded jam schedule:

- ``pneumatic`` -- whole-message capsules, one per tube segment at a
  time (physical exclusivity, no interleaving, no preemption), station
  FIFO queues, diverter routing by shortest path recomputed around
  blocked segments, and a shared air-pressure budget that slows every
  moving capsule when many are pushed at once.
- ``pneumatic_priority`` -- the same, but urgent capsules jump station
  queues, with aging (see ``NetworkConfig.aging_threshold_ticks``) so
  bulk cannot starve forever.  Priority never preempts a capsule
  already in a tube.
- ``packet`` -- packet-switching baseline: messages split into packets
  with per-packet overhead, segments share bandwidth statistically
  (equal processor sharing among transmitting packets, bounded by an
  in-flight limit so station queues are real), reassembly waits for
  the slowest packet, and a jam drops the packets on the segment,
  which are retransmitted from the station they entered it from
  (counted, never silently lost).
- ``packet_priority`` -- the ablation: packet switching with the same
  urgent-first aging queues.

Tick order, every tick: (1) jams starting/ending take effect -- packet
drops happen here; (2) messages arriving this tick join their source
station queue; (3) diverters dispatch queued capsules/packets onto
free, unjammed next segments in queue order; (4) capsules/packets in
segments progress, and completions land at the next station (or are
delivered) at the end of the tick.  A capsule dispatched at tick ``t``
with ``w`` ticks of work at full pressure is delivered at time
``t + w`` on a one-hop trip, so latency = delivery - arrival in ticks
and a capsule dispatched the tick it queues has zero queue wait.

Station queues are per station with one tube mouth per segment: queue
order decides who gets a contested segment, but a capsule waiting for a
busy segment does not block capsules headed for other segments.
Head-of-line blocking is therefore per segment, which is where the
physical exclusivity actually is.  Shortest-path routing ignores
occupancy -- a busy segment is queued for, not routed around; only a
blockage makes a diverter recompute and reroute (counted).

The run terminates at the tick cap; unfinished messages are counted as
undelivered, never silently dropped.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from .core import (
    POLICIES,
    BlockageEvent,
    Message,
    NetworkConfig,
    Scenario,
    Segment,
    SegmentKey,
    default_config,
    generate_blockages,
    generate_demand,
    jain_fairness,
    next_hop,
    percentile,
    resolve_scenario,
)

__all__ = ["simulate"]

_EPS = 1e-9


@dataclass
class _CapsuleState:
    msg: Message
    station: str
    enqueue_tick: int
    queue_wait: int = 0
    planned_next: Optional[str] = None
    segment: Optional[Segment] = None
    to_station: Optional[str] = None
    remaining: float = 0.0
    stuck_counted: bool = False


@dataclass
class _PacketState:
    msg: Message
    index: int
    payload_units: int
    station: str
    enqueue_tick: int
    queue_wait: int = 0
    planned_next: Optional[str] = None
    segment: Optional[Segment] = None
    from_station: Optional[str] = None
    to_station: Optional[str] = None
    phase: str = "queued"  # queued | transmitting | propagating
    remaining_units: float = 0.0
    propagation_remaining: int = 0


class _Run:
    """Shared bookkeeping for one simulation run."""

    def __init__(
        self,
        policy: str,
        scenario: Scenario,
        seed: int,
        tick_cap: int,
        config: NetworkConfig,
        demand: Sequence[Message],
        blockages: Sequence[BlockageEvent],
    ) -> None:
        self.policy = policy
        self.scenario = scenario
        self.seed = seed
        self.tick_cap = tick_cap
        self.config = config
        self.demand = sorted(demand, key=lambda m: (m.arrival, m.id))
        self.priority = policy.endswith("_priority")
        # Jam schedule indexed by tick.
        self.jam_starts: Dict[int, List[SegmentKey]] = {}
        self.jam_ends: Dict[int, List[SegmentKey]] = {}
        known_segments = {seg.key for seg in config.segments}
        for event in blockages:
            if event.segment not in known_segments:
                raise ValueError("blockage on unknown segment: %r" % (event,))
            self.jam_starts.setdefault(event.start, []).append(event.segment)
            self.jam_ends.setdefault(event.end, []).append(event.segment)
        self.jam_counts: Dict[SegmentKey, int] = {}
        self.blocked: FrozenSet[SegmentKey] = frozenset()
        # Metrics accumulators.
        self.spawned: List[Message] = []
        self.delivered_ids: Set[int] = set()
        self.latencies: List[float] = []
        self.latencies_by_class: Dict[str, List[float]] = {}
        self.queue_waits: List[float] = []
        self.reassembly_waits: List[float] = []
        self.blocked_ticks = 0
        self.stuck_capsules = 0
        self.stuck_ticks = 0
        self.reroutes = 0
        self.retransmissions = 0
        self.segment_busy_ticks: Dict[SegmentKey, int] = {
            seg.key: 0 for seg in config.segments
        }
        self.transmitted_units = 0.0
        self.elapsed_ticks = 0
        self._route_cache: Dict[Tuple[str, str, FrozenSet[SegmentKey]], Optional[str]] = {}

    # -- shared helpers -------------------------------------------------

    def route(self, src: str, dst: str) -> Optional[str]:
        key = (src, dst, self.blocked)
        if key not in self._route_cache:
            self._route_cache[key] = next_hop(self.config, src, dst, self.blocked)
        return self._route_cache[key]

    def queue_key(self, urgent: bool, enqueue_tick: int, msg_id: int, index: int, tick: int):
        """Station-queue order.  FIFO normally.  Under priority
        policies, order by descending score -- urgent base 1 plus
        ``waited / aging_threshold_ticks`` for everyone -- then FIFO.
        An urgent capsule jumps non-urgent traffic queued less than a
        threshold before it; older traffic keeps its place, which
        bounds how many later arrivals can overtake a waiting capsule
        and so prevents starvation."""
        if self.priority:
            waited = tick - enqueue_tick
            score = (1.0 if urgent else 0.0) + waited / self.config.aging_threshold_ticks
            return (-score, enqueue_tick, msg_id, index)
        return (0.0, enqueue_tick, msg_id, index)

    def begin_tick(self, tick: int) -> List[SegmentKey]:
        """Apply jam starts/ends; return segments that newly jammed."""
        for key in self.jam_ends.get(tick, ()):
            if self.jam_counts.get(key, 0) > 0:
                self.jam_counts[key] -= 1
        newly: List[SegmentKey] = []
        for key in self.jam_starts.get(tick, ()):
            if self.jam_counts.get(key, 0) == 0:
                newly.append(key)
            self.jam_counts[key] = self.jam_counts.get(key, 0) + 1
        self.blocked = frozenset(
            key for key, count in self.jam_counts.items() if count > 0
        )
        self.blocked_ticks += len(self.blocked)
        return newly

    def record_delivery(self, msg: Message, delivery_tick: int, queue_wait: float,
                        reassembly_wait: float = 0.0) -> None:
        self.delivered_ids.add(msg.id)
        latency = float(delivery_tick - msg.arrival)
        self.latencies.append(latency)
        self.latencies_by_class.setdefault(msg.traffic_class, []).append(latency)
        self.queue_waits.append(float(queue_wait))
        self.reassembly_waits.append(float(reassembly_wait))

    def metrics(self) -> Dict[str, object]:
        spawned = len(self.spawned)
        delivered = len(self.delivered_ids)
        elapsed = self.elapsed_ticks
        lat = self.latencies
        # Fairness: Jain index over per-group delivery ratios
        # (delivered / spawned), grouped by (source station, class) for
        # the headline number, with by-station and by-class alongside.
        def fairness(key_of) -> float:
            groups: Dict[object, List[int]] = {}
            for msg in self.spawned:
                bucket = groups.setdefault(key_of(msg), [0, 0])
                bucket[0] += 1
                if msg.id in self.delivered_ids:
                    bucket[1] += 1
            return jain_fairness(
                [done / total for total, done in groups.values()]
            )

        segment_utilisation_by_segment = {
            "%s-%s" % key: (busy / elapsed if elapsed else 0.0)
            for key, busy in sorted(self.segment_busy_ticks.items())
        }
        total_busy = sum(self.segment_busy_ticks.values())
        n_segments = len(self.config.segments)
        return {
            "policy": self.policy,
            "scenario": self.scenario.name,
            "seed": self.seed,
            "spawned": spawned,
            "delivered": delivered,
            "undelivered": spawned - delivered,
            "demand_total": len(self.demand),
            "unspawned": len(self.demand) - spawned,
            "mean_latency": (sum(lat) / len(lat)) if lat else 0.0,
            # Per-class means make the priority policies' redistribution
            # visible: aggregate latency barely moves when urgent
            # traffic jumps the queue at bulk's expense.
            "mean_latency_by_class": {
                cls: (sum(vals) / len(vals)) if vals else 0.0
                for cls, vals in sorted(self.latencies_by_class.items())
            },
            "delivered_by_class": {
                cls: len(vals)
                for cls, vals in sorted(self.latencies_by_class.items())
            },
            "p95_latency": percentile(lat, 95),
            "max_latency": max(lat) if lat else 0.0,
            "throughput_per_tick": (delivered / elapsed) if elapsed else 0.0,
            "mean_queue_wait": (
                sum(self.queue_waits) / len(self.queue_waits)
                if self.queue_waits
                else 0.0
            ),
            "mean_reassembly_wait": (
                sum(self.reassembly_waits) / len(self.reassembly_waits)
                if self.reassembly_waits
                else 0.0
            ),
            "blocked_ticks": self.blocked_ticks,
            "stuck_capsules": self.stuck_capsules,
            "stuck_ticks": self.stuck_ticks,
            "reroutes": self.reroutes,
            "retransmissions": self.retransmissions,
            "jain_fairness": fairness(lambda m: (m.src, m.traffic_class)),
            "jain_fairness_by_station": fairness(lambda m: m.src),
            "jain_fairness_by_class": fairness(lambda m: m.traffic_class),
            "segment_utilisation": (
                total_busy / (n_segments * elapsed) if elapsed else 0.0
            ),
            "segment_utilisation_by_segment": segment_utilisation_by_segment,
            "segment_bandwidth_utilisation": (
                self.transmitted_units
                / (self.config.segment_bandwidth * n_segments * elapsed)
                if elapsed
                else 0.0
            ),
            "elapsed_ticks": elapsed,
            "tick_cap": self.tick_cap,
        }


def _run_pneumatic(run: _Run) -> Dict[str, object]:
    cfg = run.config
    queue: List[_CapsuleState] = []
    active: List[_CapsuleState] = []
    occupied: Dict[SegmentKey, _CapsuleState] = {}
    demand_index = 0

    for tick in range(run.tick_cap):
        run.begin_tick(tick)
        while demand_index < len(run.demand) and run.demand[demand_index].arrival <= tick:
            msg = run.demand[demand_index]
            demand_index += 1
            run.spawned.append(msg)
            queue.append(
                _CapsuleState(msg=msg, station=msg.src, enqueue_tick=msg.arrival)
            )

        # Dispatch: queue order decides contested segments; a capsule
        # whose segment is busy or whose route is fully blocked waits
        # without blocking capsules for other segments.
        queue.sort(
            key=lambda s: run.queue_key(s.msg.urgent, s.enqueue_tick, s.msg.id, 0, tick)
        )
        still_queued: List[_CapsuleState] = []
        for state in queue:
            hop = run.route(state.station, state.msg.dst)
            if hop is None:
                still_queued.append(state)
                continue
            if state.planned_next is not None and hop != state.planned_next:
                run.reroutes += 1
            state.planned_next = hop
            segment = cfg.segment_between(state.station, hop)
            assert segment is not None  # route only returns neighbours
            if segment.key in occupied or segment.key in run.blocked:
                still_queued.append(state)
                continue
            state.queue_wait += tick - state.enqueue_tick
            state.segment = segment
            state.to_station = hop
            state.remaining = cfg.capsule_work_ticks(segment, state.msg.size)
            occupied[segment.key] = state
            active.append(state)
        queue = still_queued

        # Progress under the shared air-pressure budget.  Capsules in a
        # jammed segment are stuck: no progress, counted once each.
        moving = [s for s in active if s.segment.key not in run.blocked]
        if moving:
            factor = min(1.0, cfg.pressure_capacity / len(moving))
            factor = max(cfg.pressure_min_factor, factor)
        else:
            factor = 1.0
        still_active: List[_CapsuleState] = []
        for state in active:
            segment = state.segment
            assert segment is not None
            run.segment_busy_ticks[segment.key] += 1
            if segment.key in run.blocked:
                run.stuck_ticks += 1
                if not state.stuck_counted:
                    state.stuck_counted = True
                    run.stuck_capsules += 1
                still_active.append(state)
                continue
            state.remaining -= factor
            if state.remaining > _EPS:
                still_active.append(state)
                continue
            del occupied[segment.key]
            state.segment = None
            arrived = state.to_station
            state.to_station = None
            if arrived == state.msg.dst:
                run.record_delivery(state.msg, tick + 1, state.queue_wait)
            else:
                state.station = arrived
                state.enqueue_tick = tick + 1
                state.planned_next = None
                queue.append(state)
        active = still_active
        run.elapsed_ticks = tick + 1
        if demand_index >= len(run.demand) and not queue and not active:
            break
        if (
            not queue
            and not active
            and demand_index < len(run.demand)
            and run.demand[demand_index].arrival >= run.tick_cap
        ):
            break
    return run.metrics()


def _run_packet(run: _Run) -> Dict[str, object]:
    cfg = run.config
    queue: List[_PacketState] = []
    active: List[_PacketState] = []
    # Per-message reassembly bookkeeping.
    packet_total: Dict[int, int] = {}
    packet_arrived: Dict[int, int] = {}
    first_arrival: Dict[int, int] = {}
    queue_wait_sum: Dict[int, int] = {}
    demand_index = 0

    for tick in range(run.tick_cap):
        newly_jammed = set(run.begin_tick(tick))
        if newly_jammed:
            # Packets on a segment that just jammed are lost and
            # retransmitted from the station they entered it from.
            # Their planned next hop is kept, so a diverter sending
            # them a different way counts as a reroute.
            survivors: List[_PacketState] = []
            for packet in active:
                segment = packet.segment
                assert segment is not None
                if segment.key in newly_jammed:
                    run.retransmissions += 1
                    packet.station = packet.from_station or packet.station
                    packet.planned_next = packet.to_station
                    packet.segment = None
                    packet.from_station = None
                    packet.to_station = None
                    packet.phase = "queued"
                    packet.enqueue_tick = tick
                    queue.append(packet)
                else:
                    survivors.append(packet)
            active = survivors

        while demand_index < len(run.demand) and run.demand[demand_index].arrival <= tick:
            msg = run.demand[demand_index]
            demand_index += 1
            run.spawned.append(msg)
            n_packets = math.ceil(msg.size / cfg.packet_size)
            packet_total[msg.id] = n_packets
            packet_arrived[msg.id] = 0
            queue_wait_sum[msg.id] = 0
            for index in range(n_packets):
                payload = min(cfg.packet_size, msg.size - index * cfg.packet_size)
                queue.append(
                    _PacketState(
                        msg=msg,
                        index=index,
                        payload_units=payload,
                        station=msg.src,
                        enqueue_tick=msg.arrival,
                    )
                )

        # Dispatch onto segments with a free in-flight slot, in queue
        # order.  Routing avoids blocked segments, so queued packets
        # reroute around jams or wait when no route exists.
        transmitting_count: Dict[SegmentKey, int] = {}
        for packet in active:
            if packet.phase == "transmitting":
                assert packet.segment is not None
                key = packet.segment.key
                transmitting_count[key] = transmitting_count.get(key, 0) + 1
        queue.sort(
            key=lambda p: run.queue_key(
                p.msg.urgent, p.enqueue_tick, p.msg.id, p.index, tick
            )
        )
        still_queued: List[_PacketState] = []
        for packet in queue:
            hop = run.route(packet.station, packet.msg.dst)
            if hop is None:
                still_queued.append(packet)
                continue
            if packet.planned_next is not None and hop != packet.planned_next:
                run.reroutes += 1
            packet.planned_next = hop
            segment = cfg.segment_between(packet.station, hop)
            assert segment is not None
            if segment.key in run.blocked:
                still_queued.append(packet)
                continue
            if transmitting_count.get(segment.key, 0) >= cfg.packet_inflight_limit:
                still_queued.append(packet)
                continue
            packet.queue_wait += tick - packet.enqueue_tick
            packet.segment = segment
            packet.from_station = packet.station
            packet.to_station = hop
            packet.phase = "transmitting"
            packet.remaining_units = float(
                packet.payload_units + cfg.packet_overhead_units
            )
            transmitting_count[segment.key] = (
                transmitting_count.get(segment.key, 0) + 1
            )
            active.append(packet)
        queue = still_queued

        # Progress: transmitting packets share segment bandwidth
        # equally; propagating packets just count down travel ticks.
        transmitting: Dict[SegmentKey, List[_PacketState]] = {}
        busy_segments: Set[SegmentKey] = set()
        for packet in active:
            assert packet.segment is not None
            busy_segments.add(packet.segment.key)
            if packet.phase == "transmitting":
                transmitting.setdefault(packet.segment.key, []).append(packet)
        for key in busy_segments:
            run.segment_busy_ticks[key] += 1
        finished_transmitting: Set[int] = set()
        for packets in transmitting.values():
            share = cfg.segment_bandwidth / len(packets)
            for packet in packets:
                run.transmitted_units += min(share, packet.remaining_units)
                packet.remaining_units -= share
                if packet.remaining_units <= _EPS:
                    finished_transmitting.add(id(packet))
        still_active: List[_PacketState] = []
        for packet in active:
            segment = packet.segment
            assert segment is not None
            if packet.phase == "transmitting":
                if id(packet) in finished_transmitting:
                    packet.phase = "propagating"
                    packet.propagation_remaining = segment.travel_ticks
                still_active.append(packet)
                continue
            packet.propagation_remaining -= 1
            if packet.propagation_remaining > 0:
                still_active.append(packet)
                continue
            arrived = packet.to_station
            packet.segment = None
            packet.from_station = None
            packet.to_station = None
            packet.phase = "queued"
            if arrived == packet.msg.dst:
                msg = packet.msg
                packet_arrived[msg.id] += 1
                queue_wait_sum[msg.id] += packet.queue_wait
                if msg.id not in first_arrival:
                    first_arrival[msg.id] = tick + 1
                if packet_arrived[msg.id] == packet_total[msg.id]:
                    # Reassembly waits for the slowest packet.
                    run.record_delivery(
                        msg,
                        tick + 1,
                        queue_wait_sum[msg.id] / packet_total[msg.id],
                        reassembly_wait=(tick + 1) - first_arrival[msg.id],
                    )
            else:
                packet.station = arrived
                packet.enqueue_tick = tick + 1
                packet.planned_next = None
                queue.append(packet)
        active = still_active
        run.elapsed_ticks = tick + 1
        if demand_index >= len(run.demand) and not queue and not active:
            break
        if (
            not queue
            and not active
            and demand_index < len(run.demand)
            and run.demand[demand_index].arrival >= run.tick_cap
        ):
            break
    return run.metrics()


def simulate(
    policy: str,
    scenario: "Scenario | str",
    seed: int = 42,
    ticks: Optional[int] = None,
    config: Optional[NetworkConfig] = None,
    demand: Optional[Sequence[Message]] = None,
    blockages: Optional[Sequence[BlockageEvent]] = None,
) -> Dict[str, object]:
    """Run one policy on one scenario and return a metrics dict.

    Deterministic per ``(policy, scenario, seed)``.  Demand and the jam
    schedule are generated from ``(scenario, seed)`` only, so all
    policies face identical demand; ``demand`` / ``blockages`` may be
    injected instead (tests, what-if runs) without changing that.

    ``ticks`` is the tick cap (default: the scenario's).  Messages that
    arrive before the cap are ``spawned``; spawned but unfinished at
    the cap are ``undelivered`` -- counted, never silently dropped.
    Latency is delivery tick minus arrival tick, over delivered
    messages.  ``mean_queue_wait`` is per delivered message: total
    station-queue ticks for a capsule, mean per-packet station-queue
    ticks for a packet message.  ``segment_utilisation`` is the
    fraction of segment-ticks occupied (capsule present, or at least
    one packet transmitting/propagating).  All values are JSON-native.
    """
    if policy not in POLICIES:
        raise ValueError(
            "unknown policy %r; known: %s" % (policy, ", ".join(POLICIES))
        )
    sc = resolve_scenario(scenario)
    cfg = config if config is not None else default_config()
    tick_cap = sc.tick_cap if ticks is None else ticks
    if not isinstance(tick_cap, int) or tick_cap < 1:
        raise ValueError("ticks must be a positive int")
    run_demand = (
        tuple(demand) if demand is not None else generate_demand(sc, seed, cfg)
    )
    known = set(cfg.stations)
    seen_ids: Set[int] = set()
    for msg in run_demand:
        if msg.src not in known or msg.dst not in known:
            raise ValueError("message station not in config: %r" % (msg,))
        if msg.id in seen_ids:
            raise ValueError("duplicate message id: %r" % (msg.id,))
        seen_ids.add(msg.id)
    run_blockages = (
        tuple(blockages)
        if blockages is not None
        else generate_blockages(sc, seed, cfg, horizon=tick_cap)
    )
    run = _Run(policy, sc, seed, tick_cap, cfg, run_demand, run_blockages)
    if not run_demand:
        return run.metrics()
    if policy.startswith("pneumatic"):
        return _run_pneumatic(run)
    return _run_packet(run)
