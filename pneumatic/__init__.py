"""Pneumatic Protocol -- tube transport for messages (simulation only).

Capsules in tubes, air-pressure routing, diverters, tube blockages,
station queues, physical exclusivity -- benchmarked honestly against
packet switching on identical seeded demand.  See ``CONTRACT.md``.
"""

from .core import (
    POLICIES,
    SCENARIOS,
    BlockageEvent,
    Capsule,
    Message,
    NetworkConfig,
    Scenario,
    Segment,
    default_config,
    generate_blockages,
    generate_demand,
    jain_fairness,
    next_hop,
    percentile,
    segment_key,
    shortest_path,
)
from .sim import simulate

__all__ = [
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
    "segment_key",
    "shortest_path",
    "simulate",
]
