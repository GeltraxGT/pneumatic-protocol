import json
import unittest
from dataclasses import replace

from pneumatic import (
    POLICIES,
    SCENARIOS,
    BlockageEvent,
    Message,
    NetworkConfig,
    Scenario,
    Segment,
    default_config,
    generate_demand,
    simulate,
)

CONTRACT_METRICS = {
    "spawned",
    "delivered",
    "undelivered",
    "mean_latency",
    "p95_latency",
    "max_latency",
    "throughput_per_tick",
    "mean_queue_wait",
    "blocked_ticks",
    "stuck_capsules",
    "reroutes",
    "retransmissions",
    "jain_fairness",
    "segment_utilisation",
}

CUSTOM = Scenario(name="custom", message_count=0, tick_cap=1000)


def line_config(**overrides):
    """Two stations, one 3-tick tube.  A size-4 capsule needs
    3 + ceil(4/4) = 4 ticks of work on it."""
    cfg = NetworkConfig(stations=("A", "B"), segments=(Segment("A", "B", 3),))
    return replace(cfg, **overrides) if overrides else cfg


def triangle_config():
    """A-C direct (3) is shortest; A-B-C (2+2) is the detour."""
    return NetworkConfig(
        stations=("A", "B", "C"),
        segments=(Segment("A", "B", 2), Segment("B", "C", 2), Segment("A", "C", 3)),
    )


def run(policy, demand, config, blockages=(), ticks=None):
    return simulate(
        policy,
        CUSTOM,
        config=config,
        demand=demand,
        blockages=blockages,
        ticks=ticks,
    )


class PneumaticTest(unittest.TestCase):
    def test_single_capsule_latency_is_travel_plus_size(self):
        m = run("pneumatic", [Message(0, "A", "B", 4, 0)], line_config())
        self.assertEqual(m["delivered"], 1)
        self.assertEqual(m["mean_latency"], 4.0)
        self.assertEqual(m["mean_queue_wait"], 0.0)
        self.assertEqual(m["segment_utilisation"], 1.0)

    def test_bigger_capsule_occupies_tube_longer(self):
        m = run("pneumatic", [Message(0, "A", "B", 16, 0)], line_config())
        self.assertEqual(m["mean_latency"], 7.0)  # 3 travel + 16/4 size

    def test_segment_exclusivity_serialises_capsules(self):
        demand = [Message(0, "A", "B", 4, 0), Message(1, "A", "B", 4, 0)]
        m = run("pneumatic", demand, line_config())
        # Latencies 4 and 8: the second capsule queues for the tube.
        self.assertEqual(m["mean_latency"], 6.0)
        self.assertEqual(m["max_latency"], 8.0)
        self.assertEqual(m["mean_queue_wait"], 2.0)

    def test_exclusivity_is_bidirectional(self):
        demand = [Message(0, "A", "B", 4, 0), Message(1, "B", "A", 4, 0)]
        m = run("pneumatic", demand, line_config(), ticks=4)
        self.assertEqual(m["spawned"], 2)
        self.assertEqual(m["delivered"], 1)
        self.assertEqual(m["undelivered"], 1)
        # One (station, class) group fully delivered, the other not.
        self.assertEqual(m["jain_fairness"], 0.5)

    def test_multi_hop_capsule_queues_at_each_station(self):
        cfg = triangle_config()
        blocked = [BlockageEvent(("A", "C"), start=0, duration=100)]
        m = run("pneumatic", [Message(0, "A", "C", 4, 0)], cfg, blocked)
        self.assertEqual(m["mean_latency"], 6.0)  # (2+1) + (2+1) via B
        self.assertEqual(m["mean_queue_wait"], 0.0)

    def test_pressure_coupling_slows_parallel_capsules(self):
        leaves = ["L%d" % i for i in range(6)]
        cfg = NetworkConfig(
            stations=tuple(["O"] + leaves),
            segments=tuple(Segment("O", leaf, 3) for leaf in leaves),
        )
        demand = [Message(i, leaf, "O", 4, 0) for i, leaf in enumerate(leaves)]
        alone = run("pneumatic", demand[:1], cfg)
        self.assertEqual(alone["mean_latency"], 4.0)
        # Six capsules moving against a pressure budget of four: all
        # slow by 4/6, so 4 ticks of work take 6 ticks.
        crowded = run("pneumatic", demand, cfg)
        self.assertEqual(crowded["mean_latency"], 6.0)
        # With an ample pressure budget there is no slowdown.
        ample = run("pneumatic", demand, replace(cfg, pressure_capacity=100.0))
        self.assertEqual(ample["mean_latency"], 4.0)


class PriorityTest(unittest.TestCase):
    def _queued_demand(self):
        # Occupier holds the tube for 11 ticks; a standard capsule
        # queues at t=1 and an urgent one at t=2.
        cfg = NetworkConfig(stations=("A", "B"), segments=(Segment("A", "B", 10),))
        demand = [
            Message(0, "A", "B", 4, 0),
            Message(1, "A", "B", 4, 1),
            Message(2, "A", "B", 4, 2, urgent=True),
        ]
        return cfg, demand

    def test_urgent_jumps_station_queue(self):
        cfg, demand = self._queued_demand()
        fifo = run("pneumatic", demand, cfg)
        prio = run("pneumatic_priority", demand, cfg)
        self.assertLess(
            prio["mean_latency_by_class"]["urgent"],
            fifo["mean_latency_by_class"]["urgent"],
        )
        self.assertGreater(
            prio["mean_latency_by_class"]["standard"],
            fifo["mean_latency_by_class"]["standard"],
        )
        self.assertEqual(prio["delivered"], 3)

    def test_aging_protects_long_waiting_bulk(self):
        # A huge capsule holds the tube 43 ticks.  Bulk queues at t=1,
        # urgent arrives at t=40 -- more than the 30-tick aging
        # threshold later, so bulk keeps its place and goes first.
        demand = [
            Message(0, "A", "B", 160, 0),
            Message(1, "A", "B", 4, 1),
            Message(2, "A", "B", 4, 40, urgent=True),
        ]
        m = run("pneumatic_priority", demand, line_config())
        self.assertEqual(m["delivered"], 3)
        self.assertEqual(m["mean_latency_by_class"]["standard"], 46.0)
        self.assertEqual(m["mean_latency_by_class"]["urgent"], 11.0)


class BlockageTest(unittest.TestCase):
    def test_capsule_queues_when_no_route(self):
        blocked = [BlockageEvent(("A", "B"), start=0, duration=5)]
        m = run("pneumatic", [Message(0, "A", "B", 4, 0)], line_config(), blocked)
        self.assertEqual(m["mean_latency"], 9.0)  # waits 5, travels 4
        self.assertEqual(m["blocked_ticks"], 5)
        self.assertEqual(m["stuck_capsules"], 0)
        self.assertEqual(m["reroutes"], 0)

    def test_stuck_capsule_and_rerouting_capsule(self):
        cfg = triangle_config()
        demand = [Message(0, "A", "C", 4, 0), Message(1, "A", "C", 4, 0)]
        # Direct tube jams at t=2 for 10 ticks, with capsule 0 inside
        # it; capsule 1 was queued for it and reroutes via B.
        blocked = [BlockageEvent(("A", "C"), start=2, duration=10)]
        m = run("pneumatic", demand, cfg, blocked)
        self.assertEqual(m["delivered"], 2)
        self.assertEqual(m["stuck_capsules"], 1)
        self.assertEqual(m["stuck_ticks"], 10)
        self.assertEqual(m["reroutes"], 1)
        # Capsule 1 via B: dispatched t=2, delivered t=8.
        # Capsule 0: 2 ticks progress, 10 stuck, 2 more, delivered t=14.
        self.assertEqual(m["mean_latency"], 11.0)
        self.assertEqual(m["max_latency"], 14.0)


class PacketTest(unittest.TestCase):
    def test_packet_overhead_costs_latency_at_light_load(self):
        demand = [Message(0, "A", "B", 4, 0)]
        capsule = run("pneumatic", demand, line_config())
        packet = run("packet", demand, line_config())
        self.assertEqual(capsule["mean_latency"], 4.0)
        # One packet, 4 payload + 1 overhead units at bandwidth 2:
        # 3 ticks transmitting + 3 propagating.
        self.assertEqual(packet["mean_latency"], 6.0)

    def test_packets_share_bandwidth_instead_of_serialising(self):
        demand = [Message(0, "A", "B", 1, 0), Message(1, "A", "B", 1, 0)]
        capsule = run("pneumatic", demand, line_config())
        packet = run("packet", demand, line_config())
        self.assertEqual(capsule["max_latency"], 8.0)  # second queues
        self.assertEqual(packet["max_latency"], 5.0)  # both share, both arrive
        self.assertEqual(packet["mean_latency"], 5.0)

    def test_reassembly_waits_for_slowest_packet(self):
        cfg = line_config(packet_inflight_limit=1)
        m = run("packet", [Message(0, "A", "B", 12, 0)], cfg)
        # Three packets transmit one at a time (3 ticks each) then
        # propagate 3 ticks: arrivals at t=6, 9, 12.
        self.assertEqual(m["mean_latency"], 12.0)
        self.assertEqual(m["mean_reassembly_wait"], 6.0)
        self.assertEqual(m["mean_queue_wait"], 3.0)

    def test_jam_drops_packets_which_are_retransmitted(self):
        demand = [Message(0, "A", "B", 8, 0)]
        blocked = [BlockageEvent(("A", "B"), start=2, duration=3)]
        m = run("packet", demand, line_config(), blocked)
        self.assertEqual(m["delivered"], 1)
        self.assertEqual(m["retransmissions"], 2)  # both packets lost
        self.assertEqual(m["stuck_capsules"], 0)
        # Retransmitted after the jam clears at t=5: 5 ticks sharing
        # transmission + 3 propagating = delivered t=13.
        self.assertEqual(m["mean_latency"], 13.0)

    def test_packet_reroutes_around_jam(self):
        cfg = triangle_config()
        demand = [Message(0, "A", "C", 4, 0)]
        blocked = [BlockageEvent(("A", "C"), start=1, duration=20)]
        m = run("packet", demand, cfg, blocked)
        self.assertEqual(m["delivered"], 1)
        self.assertEqual(m["retransmissions"], 1)
        self.assertEqual(m["reroutes"], 1)


class SimulateApiTest(unittest.TestCase):
    def test_metrics_contract_keys_and_json(self):
        m = simulate("pneumatic", "light", seed=42)
        self.assertTrue(CONTRACT_METRICS.issubset(m.keys()))
        json.dumps(m)  # bench writes these to results.json

    def test_deterministic_per_policy_scenario_seed(self):
        for policy in POLICIES:
            self.assertEqual(
                simulate(policy, "blockage", seed=7),
                simulate(policy, "blockage", seed=7),
            )

    def test_identical_demand_across_policies(self):
        demand = generate_demand("mixed", seed=42)
        spawned = {
            simulate(policy, "mixed", seed=42)["spawned"] for policy in POLICIES
        }
        self.assertEqual(spawned, {len(demand)})

    def test_tick_cap_counts_undelivered_never_drops(self):
        m = run("pneumatic", [Message(0, "A", "B", 4, 0)], line_config(), ticks=2)
        self.assertEqual((m["spawned"], m["delivered"], m["undelivered"]), (1, 0, 1))
        self.assertEqual(m["mean_latency"], 0.0)
        self.assertEqual(m["elapsed_ticks"], 2)

    def test_arrival_beyond_cap_is_unspawned(self):
        m = run("pneumatic", [Message(0, "A", "B", 4, 10)], line_config(), ticks=5)
        self.assertEqual(m["spawned"], 0)
        self.assertEqual(m["unspawned"], 1)
        self.assertEqual(m["undelivered"], 0)

    def test_empty_demand(self):
        m = run("packet", [], line_config())
        self.assertEqual(m["spawned"], 0)
        self.assertEqual(m["elapsed_ticks"], 0)
        self.assertEqual(m["jain_fairness"], 1.0)

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            simulate("smoke_signals", "light")
        with self.assertRaises(ValueError):
            simulate("pneumatic", "rush_hour")
        with self.assertRaises(ValueError):
            simulate("pneumatic", "light", ticks=0)
        with self.assertRaises(ValueError):  # duplicate message ids
            run(
                "pneumatic",
                [Message(0, "A", "B", 4, 0), Message(0, "A", "B", 4, 0)],
                line_config(),
            )
        with self.assertRaises(ValueError):  # blockage on unknown segment
            run(
                "pneumatic",
                [Message(0, "A", "B", 4, 0)],
                triangle_config(),
                [BlockageEvent(("A", "Z"), start=0, duration=1)],
            )
        with self.assertRaises(ValueError):  # message station not in config
            run("pneumatic", [Message(0, "A", "Z", 4, 0)], line_config())

    def test_all_policies_all_scenarios(self):
        for scenario in SCENARIOS.values():
            for policy in POLICIES:
                m = simulate(policy, scenario.name, seed=42)
                self.assertEqual(m["spawned"], scenario.message_count)
                self.assertGreater(m["delivered"], 0)
                self.assertEqual(m["undelivered"], m["spawned"] - m["delivered"])
                self.assertTrue(0.0 <= m["jain_fairness"] <= 1.0)
                self.assertTrue(0.0 <= m["segment_utilisation"] <= 1.0)
                self.assertLessEqual(m["p95_latency"], m["max_latency"])

    def test_honest_headline_results_seed42(self):
        # Observed, not assumed: capsules win latency at light load
        # (no packet overhead / reassembly), packets win under
        # contention (statistical sharing beats physical exclusivity).
        self.assertLess(
            simulate("pneumatic", "light", seed=42)["mean_latency"],
            simulate("packet", "light", seed=42)["mean_latency"],
        )
        self.assertLess(
            simulate("packet", "contention", seed=42)["mean_latency"],
            simulate("pneumatic", "contention", seed=42)["mean_latency"],
        )
        self.assertGreater(
            simulate("packet", "contention", seed=42)["throughput_per_tick"],
            simulate("pneumatic", "contention", seed=42)["throughput_per_tick"],
        )

    def test_priority_helps_urgent_under_contention(self):
        fifo = simulate("pneumatic", "contention", seed=42)
        prio = simulate("pneumatic_priority", "contention", seed=42)
        self.assertLess(
            prio["mean_latency_by_class"]["urgent"],
            fifo["mean_latency_by_class"]["urgent"],
        )
        self.assertEqual(prio["delivered"], fifo["delivered"])

    def test_default_config_is_used_by_default(self):
        m = simulate("pneumatic", "light", seed=42, config=default_config())
        self.assertEqual(m, simulate("pneumatic", "light", seed=42))


if __name__ == "__main__":
    unittest.main()
