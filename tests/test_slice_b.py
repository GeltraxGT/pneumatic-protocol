"""Slice B tests: SPEC.md, bench/bench.py, bin/pneumatic.

These tests must pass both before Slice A lands (no core in the repo)
and after integration (core present). They therefore never assume the
repository itself lacks a core: absence is tested in an isolated
temporary copy containing only bench/ + bin/, and presence is tested
against a small fake core written into that copy. The fake core is a
test fixture, not a simulation; nothing here fabricates benchmark
results for the real repo.
"""

import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

FAKE_CORE = '''
"""Fake core fixture for Slice B tests (not a simulation)."""

SCENARIOS = ["light", "steady", "contention", "burst", "blockage", "mixed"]
POLICIES = ["pneumatic", "pneumatic_priority", "packet", "packet_priority"]

_BASE = {"light": 5.0, "steady": 9.0, "contention": 20.0,
         "burst": 14.0, "blockage": 17.0, "mixed": 11.0}
_POLICY_FACTOR = {"pneumatic": 1.0, "pneumatic_priority": 0.9,
                  "packet": 1.2, "packet_priority": 1.1}


def simulate(policy, scenario, seed=42, ticks=1000):
    if policy not in POLICIES:
        raise ValueError("unknown policy %r" % policy)
    if scenario not in SCENARIOS:
        raise ValueError("unknown scenario %r" % scenario)
    mean = _BASE[scenario] * _POLICY_FACTOR[policy] + (seed % 3)
    spawned = 100
    undelivered = 2 if scenario == "blockage" else 0
    return {
        "spawned": spawned,
        "delivered": spawned - undelivered,
        "undelivered": undelivered,
        "mean_latency": mean,
        "p95_latency": mean * 1.8,
        "max_latency": mean * 2.5,
        "throughput_per_tick": (spawned - undelivered) / float(ticks),
        "mean_queue_wait": mean / 3.0,
        "blocked_ticks": 30 if scenario == "blockage" else 0,
        "stuck_capsules": 3 if scenario == "blockage" else 0,
        "reroutes": 4 if scenario == "blockage" else 0,
        "retransmissions": 6 if policy.startswith("packet") else 0,
        "jain_fairness": 0.95,
        "segment_utilisation": {"A-B": 0.5, "B-C": 0.25},
    }
'''

BROKEN_CORE = '''
SCENARIOS = ["light"]

def simulate(policy, scenario, seed=42, ticks=1000):
    raise RuntimeError("core exploded")
'''


def load_bench_module():
    spec = importlib.util.spec_from_file_location(
        "pneumatic_bench_under_test", REPO_ROOT / "bench" / "bench.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bench = load_bench_module()


def make_isolated_tree(test_case, core_source=None):
    """Temp repo copy with only bench/ + bin/ (and optionally a core)."""
    tmp = tempfile.TemporaryDirectory()
    test_case.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    (root / "bench").mkdir()
    (root / "bin").mkdir()
    shutil.copy(REPO_ROOT / "bench" / "bench.py", root / "bench" / "bench.py")
    shutil.copy(REPO_ROOT / "bin" / "pneumatic", root / "bin" / "pneumatic")
    if core_source is not None:
        package = root / "pneumatic"
        package.mkdir()
        (package / "__init__.py").write_text(core_source, encoding="utf-8")
    return root


def run_cli(root, *args):
    return subprocess.run(
        [sys.executable, str(root / "bin" / "pneumatic")] + list(args),
        capture_output=True, text=True, cwd=str(root), timeout=120,
    )


def run_bench_script(root, *args):
    return subprocess.run(
        [sys.executable, str(root / "bench" / "bench.py")] + list(args),
        capture_output=True, text=True, cwd=str(root), timeout=120,
    )


class SpecTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = (REPO_ROOT / "SPEC.md").read_text(encoding="utf-8")

    def test_explicitly_not_ietf(self):
        self.assertIn("not an IETF", self.spec)
        self.assertIn("no RFC number", self.spec)

    def test_simulation_labelled(self):
        self.assertIn("simulation", self.spec.lower())
        self.assertIn("Honest Limits", self.spec)

    def test_required_topics_present(self):
        lowered = self.spec.lower()
        for topic in (
            "capsule format",
            "station rules",
            "diverter",
            "pressure",
            "blockage",
            "mapping to messaging",
            "capsule flooding",
            "oversize",
            "diverter spoofing",
            "jam denial of service",
            "head-of-line",
            "reassembly",
            "aging",
        ):
            self.assertIn(topic, lowered, topic)

    def test_policies_and_scenarios_named(self):
        for name in bench.KNOWN_POLICIES:
            self.assertIn(name, self.spec)
        for name in bench.EXPECTED_SCENARIOS:
            self.assertIn(name, self.spec)

    def test_exit_codes_documented(self):
        self.assertIn("Exit codes", self.spec)


class BenchUnitTest(unittest.TestCase):
    def test_aggregate_math(self):
        runs = [
            {"seed": 1, "metrics": {"mean_latency": 10.0, "delivered": 5}},
            {"seed": 2, "metrics": {"mean_latency": 20.0, "delivered": 7}},
        ]
        aggregate = bench.aggregate_runs(runs)
        self.assertEqual(aggregate["mean_latency"]["mean"], 15.0)
        self.assertEqual(aggregate["mean_latency"]["min"], 10.0)
        self.assertEqual(aggregate["mean_latency"]["max"], 20.0)
        self.assertEqual(aggregate["mean_latency"]["n"], 2)
        self.assertAlmostEqual(
            aggregate["mean_latency"]["stdev"], math.sqrt(50.0)
        )

    def test_aggregate_nested_utilisation(self):
        runs = [
            {"seed": 1, "metrics": {"segment_utilisation": {"A-B": 0.4}}},
            {"seed": 2, "metrics": {"segment_utilisation": {"A-B": 0.6}}},
        ]
        aggregate = bench.aggregate_runs(runs)
        self.assertAlmostEqual(
            aggregate["segment_utilisation"]["A-B"]["mean"], 0.5
        )

    def test_zero_delivery_latency_excluded_not_zeroed(self):
        runs = [
            {"seed": 1, "metrics": {"delivered": 0, "mean_latency": 0.0}},
            {"seed": 2, "metrics": {"delivered": 3, "mean_latency": 12.0}},
        ]
        aggregate = bench.aggregate_runs(runs)
        self.assertEqual(aggregate["mean_latency"]["mean"], 12.0)
        self.assertEqual(aggregate["mean_latency"]["n"], 1)

    def test_missing_metrics_stay_missing(self):
        def simulate(policy, scenario, seed=42):
            return {"spawned": 1, "delivered": 1}

        payload = bench.run_benchmark(
            simulate, ["pneumatic"], ["light"], [42, 43]
        )
        self.assertIn("mean_latency",
                      payload["missing_metrics"]["pneumatic"]["light"])
        aggregate = payload["results"]["pneumatic"]["light"]["aggregate"]
        self.assertNotIn("mean_latency", aggregate)
        self.assertTrue(any("WARNING" in n for n in payload["notes"]))

    def test_identical_seeds_across_policies(self):
        calls = []

        def simulate(policy, scenario, seed=42):
            calls.append((policy, scenario, seed))
            return {"spawned": 1, "delivered": 1, "mean_latency": 1.0}

        bench.run_benchmark(
            simulate,
            ["pneumatic", "packet"],
            ["light", "contention"],
            [42, 43, 44, 45, 46],
        )
        for scenario in ("light", "contention"):
            for policy in ("pneumatic", "packet"):
                seeds = [s for (p, sc, s) in calls
                         if p == policy and sc == scenario]
                self.assertEqual(seeds, [42, 43, 44, 45, 46])

    def test_ticks_passed_only_when_set(self):
        seen = []

        def simulate(policy, scenario, seed=42, ticks=999):
            seen.append(ticks)
            return {"spawned": 1, "delivered": 1}

        bench.run_one(simulate, "pneumatic", "light", 42)
        bench.run_one(simulate, "pneumatic", "light", 42, ticks=123)
        self.assertEqual(seen, [999, 123])

    def test_non_dict_metrics_rejected(self):
        with self.assertRaises(bench.BenchError):
            bench.run_one(lambda *a, **k: [1, 2], "pneumatic", "light", 42)

    def test_non_finite_metrics_rejected(self):
        with self.assertRaises(bench.BenchError):
            bench.run_one(
                lambda *a, **k: {"mean_latency": float("nan")},
                "pneumatic", "light", 42,
            )

    def test_core_exception_becomes_bench_error(self):
        def simulate(policy, scenario, seed=42):
            raise RuntimeError("boom")

        with self.assertRaises(bench.BenchError):
            bench.run_one(simulate, "pneumatic", "light", 42)

    def test_default_seeds_meet_contract(self):
        self.assertGreaterEqual(len(bench.DEFAULT_SEEDS), 5)

    def test_name_list_normalisation(self):
        self.assertEqual(bench._as_name_list({"a": 1, "b": 2}), ["a", "b"])
        self.assertEqual(bench._as_name_list(("a", "b")), ["a", "b"])
        self.assertEqual(bench._as_name_list({"b", "a"}), ["a", "b"])
        self.assertIsNone(bench._as_name_list([]))
        self.assertIsNone(bench._as_name_list("light"))
        self.assertIsNone(bench._as_name_list([1, 2]))


class BenchAbsentCoreTest(unittest.TestCase):
    def test_bench_refuses_and_writes_nothing(self):
        root = make_isolated_tree(self, core_source=None)
        result = run_bench_script(root)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Refusing to fabricate", result.stderr)
        self.assertFalse((root / "bench" / "results.json").exists())

    def test_bench_refusal_preserves_existing_results(self):
        root = make_isolated_tree(self, core_source=None)
        existing = root / "bench" / "results.json"
        existing.write_text('{"old": true}\n', encoding="utf-8")
        result = run_bench_script(root)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("left untouched", result.stderr)
        self.assertEqual(existing.read_text(encoding="utf-8"),
                         '{"old": true}\n')

    def test_unknown_policy_is_usage_refusal(self):
        root = make_isolated_tree(self, core_source=FAKE_CORE)
        result = run_bench_script(root, "--policies", "telepathy")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((root / "bench" / "results.json").exists())


class BenchWithCoreTest(unittest.TestCase):
    def test_full_benchmark_writes_results(self):
        root = make_isolated_tree(self, core_source=FAKE_CORE)
        result = run_bench_script(root)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(
            (root / "bench" / "results.json").read_text(encoding="utf-8")
        )
        self.assertTrue(payload["simulation_only"])
        # Fake core advertises packet_priority, so all four policies run.
        self.assertEqual(payload["policies"], list(bench.KNOWN_POLICIES))
        self.assertEqual(payload["scenarios"],
                         list(bench.EXPECTED_SCENARIOS))
        self.assertEqual(payload["seed_count"], 5)
        self.assertEqual(payload["run_count"], 4 * 6 * 5)
        self.assertEqual(payload["missing_metrics"], {})
        cell = payload["results"]["pneumatic"]["contention"]
        self.assertEqual(len(cell["runs"]), 5)
        self.assertEqual(cell["aggregate"]["mean_latency"]["n"], 5)
        self.assertIn(
            "A-B", cell["aggregate"]["segment_utilisation"]
        )
        self.assertIn("pneumatic", result.stdout)

    def test_few_seeds_warns_in_file_and_stderr(self):
        root = make_isolated_tree(self, core_source=FAKE_CORE)
        result = run_bench_script(
            root, "--seeds", "42", "--policies", "pneumatic",
            "--scenarios", "light",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning", result.stderr.lower())
        payload = json.loads(
            (root / "bench" / "results.json").read_text(encoding="utf-8")
        )
        self.assertTrue(any("smoke run" in n for n in payload["notes"]))

    def test_broken_core_is_runtime_failure_no_file(self):
        root = make_isolated_tree(self, core_source=BROKEN_CORE)
        result = run_bench_script(root)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse((root / "bench" / "results.json").exists())


class CliTest(unittest.TestCase):
    def test_shebang_present(self):
        first_line = (REPO_ROOT / "bin" / "pneumatic").read_text(
            encoding="utf-8"
        ).splitlines()[0]
        self.assertEqual(first_line, "#!/usr/bin/env python3")

    def test_cli_constants_match_bench(self):
        cli_text = (REPO_ROOT / "bin" / "pneumatic").read_text(
            encoding="utf-8"
        )
        for name in bench.KNOWN_POLICIES + bench.EXPECTED_SCENARIOS:
            self.assertIn('"%s"' % name, cli_text)

    def test_help_lists_subcommands(self):
        root = make_isolated_tree(self)
        result = run_cli(root, "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("demo", "bench", "sim"):
            self.assertIn(command, result.stdout)

    def test_no_subcommand_is_usage_refusal(self):
        root = make_isolated_tree(self)
        result = run_cli(root)
        self.assertEqual(result.returncode, 2)

    def test_invalid_policy_is_usage_refusal(self):
        root = make_isolated_tree(self, core_source=FAKE_CORE)
        result = run_cli(root, "sim", "--policy", "telepathy")
        self.assertEqual(result.returncode, 2)

    def test_absent_core_all_subcommands_refuse(self):
        root = make_isolated_tree(self, core_source=None)
        for args in (("sim",), ("demo",), ("bench",)):
            result = run_cli(root, *args)
            self.assertEqual(result.returncode, 2,
                             "%s: %s" % (args, result.stderr))
            self.assertIn("core absent", result.stderr)
        self.assertFalse((root / "bench" / "results.json").exists())

    def test_sim_human_and_json(self):
        root = make_isolated_tree(self, core_source=FAKE_CORE)
        human = run_cli(root, "sim", "--policy", "packet",
                        "--scenario", "mixed", "--seed", "7")
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("mean_latency", human.stdout)
        self.assertIn("simulation only", human.stdout)

        machine = run_cli(root, "sim", "--policy", "packet",
                          "--scenario", "mixed", "--seed", "7", "--json")
        self.assertEqual(machine.returncode, 0, machine.stderr)
        payload = json.loads(machine.stdout)
        self.assertEqual(payload["policy"], "packet")
        self.assertEqual(payload["seed"], 7)
        self.assertIn("mean_latency", payload["metrics"])

    def test_demo_compares_policies(self):
        root = make_isolated_tree(self, core_source=FAKE_CORE)
        result = run_cli(root, "demo", "--scenario", "contention")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pneumatic", result.stdout)
        self.assertIn("packet", result.stdout)
        self.assertIn("not a conclusion", result.stdout)

        machine = run_cli(root, "demo", "--json")
        self.assertEqual(machine.returncode, 0, machine.stderr)
        payload = json.loads(machine.stdout)
        self.assertIn("pneumatic", payload)
        self.assertIn("packet", payload)

    def test_bench_subcommand_delegates(self):
        root = make_isolated_tree(self, core_source=FAKE_CORE)
        result = run_cli(root, "bench", "--policies", "pneumatic,packet",
                         "--scenarios", "light,contention")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(
            (root / "bench" / "results.json").read_text(encoding="utf-8")
        )
        self.assertEqual(payload["run_count"], 2 * 2 * 5)

    def test_broken_core_sim_is_runtime_failure(self):
        root = make_isolated_tree(self, core_source=BROKEN_CORE)
        result = run_cli(root, "sim", "--scenario", "light")
        self.assertEqual(result.returncode, 1, result.stderr)


if __name__ == "__main__":
    unittest.main()
