import unittest
from dataclasses import replace

from pneumatic import (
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
    segment_key,
    shortest_path,
)
from pneumatic.core import percentile


class ModelTest(unittest.TestCase):
    def test_capsule_is_message(self):
        self.assertIs(Capsule, Message)

    def test_traffic_classes(self):
        self.assertEqual(Message(0, "A", "B", 2, 0, urgent=True).traffic_class, "urgent")
        self.assertEqual(Message(0, "A", "B", 40, 0).traffic_class, "bulk")
        self.assertEqual(Message(0, "A", "B", 4, 0).traffic_class, "standard")

    def test_message_validation(self):
        with self.assertRaises(ValueError):
            Message(0, "A", "A", 4, 0)
        with self.assertRaises(ValueError):
            Message(0, "A", "B", 0, 0)
        with self.assertRaises(ValueError):
            Message(0, "A", "B", 4, -1)

    def test_config_validation(self):
        with self.assertRaises(ValueError):  # disconnected
            NetworkConfig(
                stations=("A", "B", "C", "D"),
                segments=(Segment("A", "B", 1), Segment("C", "D", 1)),
            )
        with self.assertRaises(ValueError):  # duplicate segment, either direction
            NetworkConfig(
                stations=("A", "B"),
                segments=(Segment("A", "B", 1), Segment("B", "A", 2)),
            )
        with self.assertRaises(ValueError):  # unknown endpoint
            NetworkConfig(stations=("A", "B"), segments=(Segment("A", "Z", 1),))
        with self.assertRaises(ValueError):
            Segment("A", "A", 1)
        with self.assertRaises(ValueError):
            Segment("A", "B", 0)

    def test_scenario_validation(self):
        with self.assertRaises(ValueError):
            Scenario(name="x", urgent_fraction=0.8, bulk_fraction=0.8)
        with self.assertRaises(ValueError):
            Scenario(name="x", arrival_pattern="sideways")

    def test_blockage_event_normalises_segment(self):
        event = BlockageEvent(segment=("S4", "S0"), start=2, duration=3)
        self.assertEqual(event.segment, ("S0", "S4"))
        self.assertEqual(event.end, 5)


class RoutingTest(unittest.TestCase):
    def test_default_topology(self):
        cfg = default_config()
        self.assertEqual(len(cfg.stations), 8)
        self.assertEqual(len(cfg.segments), 12)

    def test_shortest_path_uses_chord(self):
        cfg = default_config()
        self.assertEqual(shortest_path(cfg, "S0", "S4"), ("S0", "S4"))
        self.assertEqual(next_hop(cfg, "S0", "S4"), "S4")

    def test_diverter_reroutes_around_blockage(self):
        cfg = default_config()
        blocked = frozenset({segment_key("S0", "S4")})
        path = shortest_path(cfg, "S0", "S4", blocked)
        self.assertIsNotNone(path)
        self.assertNotEqual(path, ("S0", "S4"))
        # Deterministic lexicographic tie-break between the two
        # 12-tick ring routes.
        self.assertEqual(path, ("S0", "S1", "S5", "S4"))

    def test_no_route_when_only_segment_blocked(self):
        cfg = NetworkConfig(stations=("A", "B"), segments=(Segment("A", "B", 3),))
        blocked = frozenset({segment_key("A", "B")})
        self.assertIsNone(shortest_path(cfg, "A", "B", blocked))
        self.assertIsNone(next_hop(cfg, "A", "B", blocked))


class GenerationTest(unittest.TestCase):
    def test_scenarios_and_policies_are_the_contract_set(self):
        self.assertEqual(
            set(SCENARIOS),
            {"light", "steady", "contention", "burst", "blockage", "mixed"},
        )
        self.assertEqual(
            POLICIES,
            ("pneumatic", "pneumatic_priority", "packet", "packet_priority"),
        )

    def test_demand_deterministic_and_seed_sensitive(self):
        self.assertEqual(
            generate_demand("steady", seed=42), generate_demand("steady", seed=42)
        )
        self.assertNotEqual(
            generate_demand("steady", seed=42), generate_demand("steady", seed=43)
        )

    def test_demand_sorted_by_arrival(self):
        demand = generate_demand("burst", seed=42)
        arrivals = [m.arrival for m in demand]
        self.assertEqual(arrivals, sorted(arrivals))
        self.assertEqual(len(demand), SCENARIOS["burst"].message_count)

    def test_contention_hot_pair_dominates(self):
        demand = generate_demand("contention", seed=42)
        hot = [m for m in demand if {m.src, m.dst} == {"S0", "S4"}]
        self.assertGreater(len(hot) / len(demand), 0.5)

    def test_mixed_has_urgent_and_bulk(self):
        demand = generate_demand("mixed", seed=42)
        classes = {m.traffic_class for m in demand}
        self.assertIn("urgent", classes)
        self.assertIn("bulk", classes)
        for msg in demand:
            if msg.urgent:
                self.assertLessEqual(msg.size, 3)

    def test_blockages_deterministic_and_non_overlapping(self):
        events = generate_blockages("blockage", seed=42)
        self.assertTrue(events)
        self.assertEqual(events, generate_blockages("blockage", seed=42))
        by_segment = {}
        for event in events:
            for other in by_segment.get(event.segment, []):
                self.assertTrue(
                    event.end <= other.start or other.end <= event.start,
                    "overlapping jams on %r" % (event.segment,),
                )
            by_segment.setdefault(event.segment, []).append(event)

    def test_no_jams_in_light_scenario(self):
        self.assertEqual(generate_blockages("light", seed=42), ())


class MetricsHelperTest(unittest.TestCase):
    def test_percentile_nearest_rank(self):
        self.assertEqual(percentile([], 95), 0.0)
        self.assertEqual(percentile([10], 95), 10.0)
        self.assertEqual(percentile(list(range(1, 101)), 95), 95.0)
        self.assertEqual(percentile([1, 2, 3, 4], 50), 2.0)

    def test_jain_fairness(self):
        self.assertEqual(jain_fairness([]), 1.0)
        self.assertEqual(jain_fairness([0.0, 0.0]), 0.0)
        self.assertEqual(jain_fairness([1.0, 1.0]), 1.0)
        self.assertEqual(jain_fairness([1.0, 0.0]), 0.5)

    def test_replace_config_keeps_caches(self):
        cfg = replace(default_config(), pressure_capacity=99.0)
        self.assertEqual(cfg.pressure_capacity, 99.0)
        self.assertIsNotNone(cfg.segment_between("S4", "S0"))


if __name__ == "__main__":
    unittest.main()
