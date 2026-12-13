"""Core model for the Pneumatic Protocol simulation.

Simulation only.  Tube transport for messages: capsules in tubes,
air-pressure routing, diverters, tube blockages, station queues and
physical exclusivity -- a tube segment carries one capsule at a time, so
contention is physical, not statistical.

This module owns the data model (stations, tube segments, messages /
capsules, scenarios), diverter routing (shortest path, recomputed around
blocked segments), and the deterministic generation of demand and of the
blockage schedule.  Demand and blockages are generated *before* a policy
runs and do not depend on the policy, so every policy faces identical
seeded demand on an identical jam schedule.

The tick engines themselves live in :mod:`pneumatic.sim`.

Python standard library only.
"""

from __future__ import annotations

import hashlib
import heapq
import math
import random
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "BULK_SIZE_THRESHOLD",
    "POLICIES",
    "SCENARIOS",
    "BlockageEvent",
    "Capsule",
    "Message",
    "NetworkConfig",
    "Scenario",
    "Segment",
    "default_config",
    "generate_blockages",
    "generate_demand",
    "jain_fairness",
    "next_hop",
    "percentile",
    "resolve_scenario",
    "segment_key",
    "shortest_path",
]

#: Policies compared on identical seeded demand.  ``packet_priority`` is
#: the optional ablation: packet switching with the same urgent-first,
#: aging station queues as ``pneumatic_priority``.
POLICIES: Tuple[str, ...] = (
    "pneumatic",
    "pneumatic_priority",
    "packet",
    "packet_priority",
)

#: A non-urgent message at least this many size units is classed "bulk"
#: (used for fairness grouping); smaller non-urgent messages are
#: "standard" and urgent messages are "urgent".
BULK_SIZE_THRESHOLD = 16

SegmentKey = Tuple[str, str]


def segment_key(a: str, b: str) -> SegmentKey:
    """Canonical undirected key for the tube segment between two stations."""
    return (a, b) if a <= b else (b, a)


@dataclass(frozen=True)
class Segment:
    """One tube segment between two stations.

    ``travel_ticks`` is the unloaded propagation time for a capsule (or a
    packet, after transmission) to traverse the segment.  The segment is
    undirected and, under the pneumatic policies, carries one capsule at
    a time in either direction.
    """

    a: str
    b: str
    travel_ticks: int
    _key: SegmentKey = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.a == self.b:
            raise ValueError("segment endpoints must differ: %r" % (self.a,))
        if not isinstance(self.travel_ticks, int) or self.travel_ticks < 1:
            raise ValueError("travel_ticks must be a positive int")
        object.__setattr__(self, "_key", segment_key(self.a, self.b))

    @property
    def key(self) -> SegmentKey:
        return self._key


@dataclass(frozen=True)
class Message:
    """A whole message.  Under the pneumatic policies it travels as one
    indivisible capsule; under the packet policies it is split.

    ``size`` is in abstract size units, ``arrival`` is the tick at which
    the message appears at its source station queue.
    """

    id: int
    src: str
    dst: str
    size: int
    arrival: int
    urgent: bool = False

    def __post_init__(self) -> None:
        if self.src == self.dst:
            raise ValueError("message src and dst must differ")
        if not isinstance(self.size, int) or self.size < 1:
            raise ValueError("message size must be a positive int")
        if not isinstance(self.arrival, int) or self.arrival < 0:
            raise ValueError("message arrival must be a non-negative int tick")

    @property
    def traffic_class(self) -> str:
        if self.urgent:
            return "urgent"
        if self.size >= BULK_SIZE_THRESHOLD:
            return "bulk"
        return "standard"


#: A capsule is a whole message: same dataclass, pneumatic name.
Capsule = Message


@dataclass(frozen=True)
class NetworkConfig:
    """Topology plus the physical / packet parameters of the model.

    Pneumatic parameters:
      ``capsule_units_per_tick`` -- a capsule occupies a segment for
        ``travel_ticks + ceil(size / capsule_units_per_tick)`` ticks of
        work: bigger capsules are slower through every tube.
      ``pressure_capacity`` -- air-pressure budget, in capsules.  While
        at most this many capsules are moving, all move at full speed;
        beyond it every moving capsule slows by the factor
        ``pressure_capacity / moving`` (floored at
        ``pressure_min_factor``), so parallelism has a physical cost.
      ``aging_threshold_ticks`` -- under the priority policies queue
        order is by score: urgent traffic starts with a base score of
        1 and every capsule/packet gains ``waited /
        aging_threshold_ticks`` as it waits.  Urgent traffic therefore
        jumps non-urgent traffic that queued less than a threshold
        before it, but traffic older than that keeps its place, so
        bulk cannot starve forever no matter how much urgent traffic
        arrives later.

    Packet parameters:
      ``packet_size`` -- payload units per packet.
      ``packet_overhead_units`` -- extra units transmitted per packet
        (headers), so splitting is not free.
      ``segment_bandwidth`` -- units per tick a segment transmits,
        shared equally (processor sharing) among the packets currently
        transmitting on it.
      ``packet_inflight_limit`` -- maximum packets transmitting on one
        segment at once; further packets wait in the station queue,
        which is what makes packet station queues (and priority) real.
        Packets in propagation do not consume bandwidth or a slot.
    """

    stations: Tuple[str, ...]
    segments: Tuple[Segment, ...]
    capsule_units_per_tick: int = 4
    pressure_capacity: float = 4.0
    pressure_min_factor: float = 0.2
    aging_threshold_ticks: int = 30
    packet_size: int = 4
    packet_overhead_units: int = 1
    segment_bandwidth: float = 2.0
    packet_inflight_limit: int = 4
    _adjacency: Dict[str, List[Tuple[str, Segment]]] = field(
        init=False, repr=False, compare=False
    )
    _segment_map: Dict[SegmentKey, Segment] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if len(self.stations) < 2:
            raise ValueError("need at least two stations")
        if len(set(self.stations)) != len(self.stations):
            raise ValueError("station names must be unique")
        known = set(self.stations)
        seen = set()
        for seg in self.segments:
            if seg.a not in known or seg.b not in known:
                raise ValueError("segment endpoint not a station: %r" % (seg,))
            if seg.key in seen:
                raise ValueError("duplicate segment: %r" % (seg.key,))
            seen.add(seg.key)
        if not self.segments:
            raise ValueError("need at least one segment")
        adjacency: Dict[str, List[Tuple[str, Segment]]] = {
            station: [] for station in self.stations
        }
        for seg in self.segments:
            adjacency[seg.a].append((seg.b, seg))
            adjacency[seg.b].append((seg.a, seg))
        for neighbours in adjacency.values():
            neighbours.sort(key=lambda item: item[0])
        object.__setattr__(self, "_adjacency", adjacency)
        object.__setattr__(
            self, "_segment_map", {seg.key: seg for seg in self.segments}
        )
        # The tube network must be connected when nothing is jammed.
        reached = {self.stations[0]}
        stack = [self.stations[0]]
        while stack:
            node = stack.pop()
            for neighbour, _seg in adjacency[node]:
                if neighbour not in reached:
                    reached.add(neighbour)
                    stack.append(neighbour)
        if reached != known:
            raise ValueError("station graph is not connected")
        if self.capsule_units_per_tick < 1:
            raise ValueError("capsule_units_per_tick must be >= 1")
        if self.pressure_capacity <= 0:
            raise ValueError("pressure_capacity must be > 0")
        if not 0 < self.pressure_min_factor <= 1:
            raise ValueError("pressure_min_factor must be in (0, 1]")
        if self.aging_threshold_ticks < 1:
            raise ValueError("aging_threshold_ticks must be >= 1")
        if self.packet_size < 1:
            raise ValueError("packet_size must be >= 1")
        if self.packet_overhead_units < 0:
            raise ValueError("packet_overhead_units must be >= 0")
        if self.segment_bandwidth <= 0:
            raise ValueError("segment_bandwidth must be > 0")
        if self.packet_inflight_limit < 1:
            raise ValueError("packet_inflight_limit must be >= 1")

    def adjacency(self) -> Dict[str, List[Tuple[str, Segment]]]:
        return self._adjacency

    def segment_between(self, a: str, b: str) -> Optional[Segment]:
        return self._segment_map.get(segment_key(a, b))

    def capsule_work_ticks(self, segment: Segment, size: int) -> float:
        """Ticks of work a capsule of ``size`` needs on ``segment`` at
        full air pressure."""
        return float(
            segment.travel_ticks
            + math.ceil(size / self.capsule_units_per_tick)
        )


def default_config() -> NetworkConfig:
    """The default network: eight stations on a ring with four chords.

    The chords give diverters real alternative routes when a segment
    jams, and the S0--S4 chord is the hot segment the contention
    scenario hammers.  Shortest paths ignore occupancy (a busy segment
    is queued for, not routed around); only blockages reroute.
    """
    stations = tuple("S%d" % i for i in range(8))
    segments = (
        Segment("S0", "S1", 3),
        Segment("S1", "S2", 3),
        Segment("S2", "S3", 4),
        Segment("S3", "S4", 3),
        Segment("S4", "S5", 3),
        Segment("S5", "S6", 4),
        Segment("S6", "S7", 3),
        Segment("S7", "S0", 3),
        Segment("S0", "S4", 5),
        Segment("S2", "S6", 5),
        Segment("S1", "S5", 6),
        Segment("S3", "S7", 6),
    )
    return NetworkConfig(stations=stations, segments=segments)


def shortest_path(
    config: NetworkConfig,
    src: str,
    dst: str,
    blocked: FrozenSet[SegmentKey] = frozenset(),
) -> Optional[Tuple[str, ...]]:
    """Diverter routing: shortest path (sum of travel ticks) from ``src``
    to ``dst`` avoiding ``blocked`` segments, or ``None`` if no route
    exists right now.  Ties break lexicographically by station sequence,
    so routing is deterministic."""
    if src not in config.stations or dst not in config.stations:
        raise ValueError("unknown station: %r -> %r" % (src, dst))
    if src == dst:
        return (src,)
    adjacency = config.adjacency()
    # Heap entries are (distance, path); the path tuple gives the
    # deterministic lexicographic tie-break.
    heap: List[Tuple[int, Tuple[str, ...]]] = [(0, (src,))]
    best: Dict[str, Tuple[int, Tuple[str, ...]]] = {src: (0, (src,))}
    while heap:
        dist, path = heapq.heappop(heap)
        node = path[-1]
        if best.get(node) != (dist, path):
            continue
        if node == dst:
            return path
        for neighbour, seg in adjacency[node]:
            if seg.key in blocked:
                continue
            candidate = (dist + seg.travel_ticks, path + (neighbour,))
            if neighbour not in best or candidate < best[neighbour]:
                best[neighbour] = candidate
                heapq.heappush(heap, candidate)
    return None


def next_hop(
    config: NetworkConfig,
    src: str,
    dst: str,
    blocked: FrozenSet[SegmentKey] = frozenset(),
) -> Optional[str]:
    """The station a diverter at ``src`` sends a capsule/packet for
    ``dst`` to next, or ``None`` when every route is blocked."""
    path = shortest_path(config, src, dst, blocked)
    if path is None or len(path) < 2:
        return None
    return path[1]


@dataclass(frozen=True)
class BlockageEvent:
    """A tube segment jammed for the window ``[start, start+duration)``."""

    segment: SegmentKey
    start: int
    duration: int

    def __post_init__(self) -> None:
        # Normalise endpoint order so callers may pass either direction.
        object.__setattr__(
            self, "segment", segment_key(self.segment[0], self.segment[1])
        )
        if self.start < 0:
            raise ValueError("blockage start must be >= 0")
        if self.duration < 1:
            raise ValueError("blockage duration must be >= 1")

    @property
    def end(self) -> int:
        return self.start + self.duration


@dataclass(frozen=True)
class Scenario:
    """Seeded demand + jam parameters for one named scenario.

    ``arrival_pattern`` is ``uniform`` (arrivals spread evenly at random
    over ``arrival_span`` ticks), ``poisson`` (exponential inter-arrival
    gaps with the same mean rate) or ``burst`` (``burst_count`` bursts,
    each spread over ``burst_width`` ticks).
    """

    name: str
    description: str = ""
    message_count: int = 100
    arrival_span: int = 400
    arrival_pattern: str = "uniform"
    burst_count: int = 4
    burst_width: int = 20
    size_min: int = 2
    size_max: int = 10
    urgent_fraction: float = 0.1
    urgent_size_max: int = 6
    bulk_fraction: float = 0.0
    bulk_size_min: int = 18
    bulk_size_max: int = 40
    hot_pair_fraction: float = 0.0
    hot_src: str = "S0"
    hot_dst: str = "S4"
    jam_probability: float = 0.0
    jam_duration_min: int = 12
    jam_duration_max: int = 36
    tick_cap: int = 3000

    def __post_init__(self) -> None:
        if self.message_count < 0:
            raise ValueError("message_count must be >= 0")
        if self.arrival_span < 1:
            raise ValueError("arrival_span must be >= 1")
        if self.arrival_pattern not in ("uniform", "poisson", "burst"):
            raise ValueError("unknown arrival_pattern: %r" % (self.arrival_pattern,))
        if self.burst_count < 1 or self.burst_width < 1:
            raise ValueError("burst_count and burst_width must be >= 1")
        if not 1 <= self.size_min <= self.size_max:
            raise ValueError("need 1 <= size_min <= size_max")
        if self.urgent_size_max < 1:
            raise ValueError("urgent_size_max must be >= 1")
        if not 1 <= self.bulk_size_min <= self.bulk_size_max:
            raise ValueError("need 1 <= bulk_size_min <= bulk_size_max")
        for label, fraction in (
            ("urgent_fraction", self.urgent_fraction),
            ("bulk_fraction", self.bulk_fraction),
            ("hot_pair_fraction", self.hot_pair_fraction),
        ):
            if not 0.0 <= fraction <= 1.0:
                raise ValueError("%s must be in [0, 1]" % label)
        if self.urgent_fraction + self.bulk_fraction > 1.0:
            raise ValueError("urgent_fraction + bulk_fraction must be <= 1")
        if self.hot_src == self.hot_dst:
            raise ValueError("hot_src and hot_dst must differ")
        if not 0.0 <= self.jam_probability <= 1.0:
            raise ValueError("jam_probability must be in [0, 1]")
        if not 1 <= self.jam_duration_min <= self.jam_duration_max:
            raise ValueError("need 1 <= jam_duration_min <= jam_duration_max")
        if self.tick_cap < 1:
            raise ValueError("tick_cap must be >= 1")


SCENARIOS: Dict[str, Scenario] = {
    "light": Scenario(
        name="light",
        description="Sparse demand, tubes mostly empty; no jams.",
        message_count=24,
        arrival_span=240,
        size_min=1,
        size_max=6,
        urgent_fraction=0.1,
        tick_cap=1200,
    ),
    "steady": Scenario(
        name="steady",
        description="Poisson arrivals at a steady moderate rate; rare jams.",
        message_count=120,
        arrival_span=600,
        arrival_pattern="poisson",
        urgent_fraction=0.15,
        jam_probability=0.0005,
        tick_cap=3000,
    ),
    "contention": Scenario(
        name="contention",
        description="Hot station pair S0<->S4: most demand wants the same "
        "chord segment; no jams, so exclusivity is isolated.",
        message_count=160,
        arrival_span=320,
        urgent_fraction=0.1,
        hot_pair_fraction=0.7,
        tick_cap=4000,
    ),
    "burst": Scenario(
        name="burst",
        description="Four arrival bursts against idle tubes; no jams.",
        message_count=140,
        arrival_span=600,
        arrival_pattern="burst",
        urgent_fraction=0.1,
        tick_cap=3000,
    ),
    "blockage": Scenario(
        name="blockage",
        description="Jam-prone tubes: segments randomly block for a "
        "window; capsules in them stick, others reroute or queue.",
        message_count=120,
        arrival_span=480,
        arrival_pattern="poisson",
        urgent_fraction=0.15,
        jam_probability=0.005,
        jam_duration_min=12,
        jam_duration_max=36,
        tick_cap=4000,
    ),
    "mixed": Scenario(
        name="mixed",
        description="Urgent small messages mixed with bulk large ones; "
        "rare jams.",
        message_count=140,
        arrival_span=420,
        urgent_fraction=0.35,
        urgent_size_max=3,
        bulk_fraction=0.35,
        bulk_size_min=18,
        bulk_size_max=40,
        jam_probability=0.0005,
        tick_cap=4000,
    ),
}


def resolve_scenario(scenario: "Scenario | str") -> Scenario:
    if isinstance(scenario, Scenario):
        return scenario
    try:
        return SCENARIOS[scenario]
    except (KeyError, TypeError):
        raise ValueError(
            "unknown scenario %r; known: %s"
            % (scenario, ", ".join(sorted(SCENARIOS)))
        ) from None


def _seeded_rng(*parts: object) -> random.Random:
    """Deterministic RNG from explicit seed material (no hash() of str,
    which is randomised per process)."""
    material = "|".join(repr(part) for part in parts).encode("utf-8")
    return random.Random(int.from_bytes(hashlib.sha256(material).digest(), "big"))


def generate_demand(
    scenario: "Scenario | str",
    seed: int = 42,
    config: Optional[NetworkConfig] = None,
) -> Tuple[Message, ...]:
    """Generate the seeded demand for a scenario.

    Identical for every policy: the policy is not part of the seed
    material.  Messages are returned sorted by (arrival, id).
    """
    sc = resolve_scenario(scenario)
    cfg = config if config is not None else default_config()
    rng = _seeded_rng("demand", sc, seed, cfg.stations)
    stations = list(cfg.stations)

    arrivals: List[int] = []
    if sc.arrival_pattern == "poisson":
        mean_gap = sc.arrival_span / max(1, sc.message_count)
        clock = 0.0
        for _ in range(sc.message_count):
            clock += rng.expovariate(1.0 / mean_gap)
            arrivals.append(int(clock))
    elif sc.arrival_pattern == "burst":
        spacing = max(1, sc.arrival_span // sc.burst_count)
        for i in range(sc.message_count):
            burst_start = (i % sc.burst_count) * spacing
            arrivals.append(burst_start + rng.randrange(sc.burst_width))
    else:  # uniform
        arrivals = [rng.randrange(sc.arrival_span) for _ in range(sc.message_count)]

    messages: List[Message] = []
    for i in range(sc.message_count):
        if rng.random() < sc.hot_pair_fraction:
            if rng.random() < 0.5:
                src, dst = sc.hot_src, sc.hot_dst
            else:
                src, dst = sc.hot_dst, sc.hot_src
            if src not in stations or dst not in stations:
                raise ValueError(
                    "hot pair %r/%r not in config stations" % (src, dst)
                )
        else:
            src = rng.choice(stations)
            dst = rng.choice([s for s in stations if s != src])
        roll = rng.random()
        if roll < sc.urgent_fraction:
            urgent = True
            size = rng.randint(1, sc.urgent_size_max)
        elif roll < sc.urgent_fraction + sc.bulk_fraction:
            urgent = False
            size = rng.randint(sc.bulk_size_min, sc.bulk_size_max)
        else:
            urgent = False
            size = rng.randint(sc.size_min, sc.size_max)
        messages.append(
            Message(
                id=i,
                src=src,
                dst=dst,
                size=size,
                arrival=arrivals[i],
                urgent=urgent,
            )
        )
    messages.sort(key=lambda m: (m.arrival, m.id))
    return tuple(messages)


def generate_blockages(
    scenario: "Scenario | str",
    seed: int = 42,
    config: Optional[NetworkConfig] = None,
    horizon: Optional[int] = None,
) -> Tuple[BlockageEvent, ...]:
    """Generate the seeded jam schedule for a scenario.

    Each tick, each segment that is not already jammed jams with
    ``jam_probability`` for a uniformly drawn duration.  Identical for
    every policy, like the demand.  ``horizon`` bounds how far ahead
    jams are drawn (default: the scenario tick cap).
    """
    sc = resolve_scenario(scenario)
    cfg = config if config is not None else default_config()
    if sc.jam_probability <= 0:
        return ()
    ticks = sc.tick_cap if horizon is None else horizon
    rng = _seeded_rng(
        "blockages",
        sc.jam_probability,
        sc.jam_duration_min,
        sc.jam_duration_max,
        seed,
        tuple(seg.key for seg in cfg.segments),
    )
    # Per segment this is the same Bernoulli-per-tick process, drawn
    # with geometric gaps between jams instead of tick by tick: the
    # number of unjammed ticks before the next jam is geometric with
    # success probability jam_probability, and the clock restarts when
    # a jam ends (a jammed segment cannot re-jam).
    events: List[BlockageEvent] = []
    log_no_jam = math.log1p(-sc.jam_probability) if sc.jam_probability < 1 else 0.0
    for seg in cfg.segments:
        tick = 0
        while tick < ticks:
            if sc.jam_probability >= 1:
                gap = 0
            else:
                gap = int(math.log(1.0 - rng.random()) / log_no_jam)
            start = tick + gap
            if start >= ticks:
                break
            duration = rng.randint(sc.jam_duration_min, sc.jam_duration_max)
            events.append(
                BlockageEvent(segment=seg.key, start=start, duration=duration)
            )
            tick = start + duration
    events.sort(key=lambda e: (e.start, e.segment))
    return tuple(events)


def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return float(ordered[min(rank, len(ordered)) - 1])


def jain_fairness(values: Iterable[float]) -> float:
    """Jain's fairness index over ``values`` in [0, 1].

    1.0 is perfectly equal.  An empty input is vacuously fair (1.0);
    all-zero input is 0.0 (nobody got anything)."""
    vals = list(values)
    if not vals:
        return 1.0
    total = sum(vals)
    squares = sum(v * v for v in vals)
    if squares == 0:
        return 0.0
    return (total * total) / (len(vals) * squares)
