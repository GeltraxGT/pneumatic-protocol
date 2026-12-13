#!/usr/bin/env python3
"""Benchmark harness for the Pneumatic Protocol simulation.

Runs every policy against every scenario on identical seeded demand
(same seed per scenario across policies, per CONTRACT.md) and writes
``bench/results.json`` with the raw per-seed metrics plus aggregates.

Honesty rules, enforced here rather than merely promised:

* If the simulation core (Slice A: ``pneumatic`` package) is absent or
  does not expose the contract API, this harness *refuses*: it exits 2
  and writes nothing. It never fabricates a results file.
* Results are written only after every run has succeeded, atomically
  (temporary file + rename), so a failed run cannot leave a partial or
  stale-looking ``results.json`` behind. A pre-existing results file is
  left untouched on refusal/failure, and the message says so.
* Missing metrics are recorded as missing, never replaced with zeros.
  Latency aggregates exclude runs that delivered nothing, because the
  mean latency of zero deliveries is undefined, not zero.

Exit codes (shared with ``bin/pneumatic``):

* 0 -- success, results written.
* 2 -- refusal: core absent/incomplete, or a usage error.
* 1 -- runtime failure: the core raised, returned non-dict/non-finite
  metrics, or the results file could not be written.

Python standard library only. Simulation only; see SPEC.md.
"""

import argparse
import importlib
import json
import math
import os
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

# Policies from CONTRACT.md. ``packet_priority`` is an optional ablation:
# it is benchmarked only when the core advertises it (via a ``POLICIES``
# constant) or when the user explicitly requests it.
DEFAULT_POLICIES = ("pneumatic", "pneumatic_priority", "packet")
OPTIONAL_POLICIES = ("packet_priority",)
KNOWN_POLICIES = DEFAULT_POLICIES + OPTIONAL_POLICIES

# Scenarios from CONTRACT.md, in contract order.
EXPECTED_SCENARIOS = (
    "light",
    "steady",
    "contention",
    "burst",
    "blockage",
    "mixed",
)

# Metric keys the contract requires ``simulate`` to return. Extra keys
# returned by the core are preserved and aggregated too.
EXPECTED_METRICS = (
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
)

# Latency statistics are undefined for a run that delivered nothing.
LATENCY_METRICS = ("mean_latency", "p95_latency", "max_latency")

DEFAULT_SEEDS = (42, 43, 44, 45, 46)
MIN_OFFICIAL_SEEDS = 5

# Where the contract API may live, in preference order: the package's
# public surface first, then the two Slice A modules.
CORE_MODULES = ("pneumatic", "pneumatic.sim", "pneumatic.core")


class CoreAbsentError(Exception):
    """The simulation core is absent or lacks the contract API (exit 2)."""


class CoreBrokenError(Exception):
    """The core is present but failed to import or run (exit 1)."""


class BenchError(Exception):
    """A benchmark run produced unusable output (exit 1)."""


class CoreHandle:
    """A loaded core: its ``simulate`` callable plus advertised names."""

    def __init__(self, simulate, scenarios, policies, source):
        self.simulate = simulate
        self.scenarios = scenarios
        self.policies = policies
        self.source = source


def repo_root():
    """Repository root, derived from this file's location (bench/..)."""
    return Path(__file__).resolve().parent.parent


def _as_name_list(value):
    """Normalise a SCENARIOS/POLICIES constant to a list of names.

    Accepts a dict (its keys, in insertion order), a list/tuple (order
    preserved), or a set/frozenset (sorted, for determinism). Returns
    None for anything else or for non-string members.
    """
    if isinstance(value, dict):
        names = list(value.keys())
    elif isinstance(value, (list, tuple)):
        names = list(value)
    elif isinstance(value, (set, frozenset)):
        names = sorted(value)
    else:
        return None
    if not names or not all(isinstance(n, str) and n for n in names):
        return None
    return names


def load_core(root=None):
    """Import the Slice A core and return a :class:`CoreHandle`.

    Raises :class:`CoreAbsentError` if no ``pneumatic`` package is
    importable or it does not expose both ``simulate`` and
    ``SCENARIOS``; raises :class:`CoreBrokenError` if the package is
    present but importing it fails for some other reason.
    """
    root = Path(root) if root is not None else repo_root()
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    importlib.invalidate_caches()

    simulate = None
    scenarios = None
    policies = None
    source = None
    absent = []
    broken = []

    for module_name in CORE_MODULES:
        if simulate is not None and scenarios is not None:
            break
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            missing = exc.name or ""
            if missing == "pneumatic" or missing.startswith("pneumatic."):
                absent.append(module_name)
            else:
                broken.append("%s: %s" % (module_name, exc))
            continue
        except Exception as exc:  # core present but import blew up
            broken.append("%s: %r" % (module_name, exc))
            continue

        candidate = getattr(module, "simulate", None)
        if simulate is None and callable(candidate):
            simulate = candidate
            source = module_name
        if scenarios is None:
            scenarios = _as_name_list(getattr(module, "SCENARIOS", None))
        if policies is None:
            for attr in ("POLICIES", "SUPPORTED_POLICIES"):
                policies = _as_name_list(getattr(module, attr, None))
                if policies is not None:
                    break

    if simulate is None or scenarios is None:
        if broken and not absent:
            raise CoreBrokenError(
                "simulation core is present but could not be imported: "
                + "; ".join(broken)
            )
        missing_bits = []
        if simulate is None:
            missing_bits.append("simulate(policy, scenario, seed=...)")
        if scenarios is None:
            missing_bits.append("SCENARIOS")
        raise CoreAbsentError(
            "simulation core absent or incomplete: no importable "
            "'pneumatic' package exposing %s (looked in %s). "
            "Refusing to fabricate benchmark results; land Slice A "
            "(pneumatic/core.py, pneumatic/sim.py) first."
            % (" and ".join(missing_bits), ", ".join(CORE_MODULES))
        )

    if policies is None:
        policies = list(DEFAULT_POLICIES)
    return CoreHandle(simulate, scenarios, policies, source)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _sanitise(value, where):
    """Convert a metric value to a JSON-safe form, or raise BenchError.

    Tuples become lists, sets become sorted lists, dict keys become
    strings. Non-finite floats (NaN/inf) are rejected: they would
    silently corrupt aggregates and are not valid JSON numbers.
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise BenchError("non-finite metric value at %s: %r" % (where, value))
        return value
    if isinstance(value, dict):
        return {str(k): _sanitise(v, where + "." + str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitise(v, where) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_sanitise(v, where) for v in value)
    raise BenchError(
        "metric value at %s is not JSON-serialisable: %r" % (where, value)
    )


def run_one(simulate, policy, scenario, seed, ticks=None):
    """Run a single simulation and return its sanitised metrics dict.

    ``ticks`` is passed only when explicitly set, so the core's own
    default applies otherwise (the contract does not fix the default).
    """
    kwargs = {"seed": seed}
    if ticks is not None:
        kwargs["ticks"] = ticks
    try:
        metrics = simulate(policy, scenario, **kwargs)
    except Exception as exc:
        raise BenchError(
            "simulate(policy=%r, scenario=%r, seed=%r) raised %r"
            % (policy, scenario, seed, exc)
        ) from exc
    if not isinstance(metrics, dict):
        raise BenchError(
            "simulate(policy=%r, scenario=%r, seed=%r) returned %r, "
            "expected a metrics dict" % (policy, scenario, seed, metrics)
        )
    return {
        str(key): _sanitise(value, "%s/%s/%s" % (policy, scenario, key))
        for key, value in metrics.items()
    }


def _summarise(values):
    """Mean / sample stdev / min / max / n for a list of numbers."""
    return {
        "mean": float(statistics.fmean(values)),
        # Sample stdev; a single seed has no spread to report.
        "stdev": float(statistics.stdev(values)) if len(values) > 1 else 0.0,
        "min": float(min(values)),
        "max": float(max(values)),
        "n": len(values),
    }


def aggregate_runs(runs):
    """Aggregate per-seed metrics into mean/stdev/min/max per metric.

    ``runs`` is a list of ``{"seed": int, "metrics": dict}``. Only
    numeric metrics are aggregated; a metric whose value is a dict of
    numbers (e.g. per-segment ``segment_utilisation``) is aggregated
    per sub-key. Missing metrics stay missing. Latency metrics skip
    runs with ``delivered == 0`` (undefined, not zero).
    """
    scalar_values = {}
    nested_values = {}
    for run in runs:
        metrics = run["metrics"]
        delivered = metrics.get("delivered")
        for key, value in metrics.items():
            if key in LATENCY_METRICS and delivered == 0:
                continue
            if _is_number(value):
                scalar_values.setdefault(key, []).append(float(value))
            elif isinstance(value, dict):
                for sub_key, sub_value in value.items():
                    if _is_number(sub_value):
                        nested_values.setdefault(key, {}).setdefault(
                            sub_key, []
                        ).append(float(sub_value))

    aggregate = {}
    for key in sorted(set(scalar_values) | set(nested_values)):
        if key in scalar_values:
            aggregate[key] = _summarise(scalar_values[key])
        else:
            aggregate[key] = {
                sub_key: _summarise(values)
                for sub_key, values in sorted(nested_values[key].items())
            }
    return aggregate


def run_benchmark(simulate, policies, scenarios, seeds, ticks=None,
                  core_source=None):
    """Run all policies x scenarios x seeds; return the results dict.

    The same seed list is used for every policy within a scenario, so
    policies face identical seeded demand as the contract requires
    (demand generation itself is the core's responsibility).
    """
    policies = list(policies)
    scenarios = list(scenarios)
    seeds = list(seeds)
    if not policies or not scenarios or not seeds:
        raise BenchError("policies, scenarios and seeds must all be non-empty")

    results = {}
    missing_metrics = {}
    for policy in policies:
        results[policy] = {}
        for scenario in scenarios:
            runs = []
            for seed in seeds:
                metrics = run_one(simulate, policy, scenario, seed, ticks=ticks)
                runs.append({"seed": seed, "metrics": metrics})
                absent = [m for m in EXPECTED_METRICS if m not in metrics]
                if absent:
                    missing_metrics.setdefault(policy, {}).setdefault(
                        scenario, sorted(set(absent))
                    )
            results[policy][scenario] = {
                "runs": runs,
                "aggregate": aggregate_runs(runs),
            }

    notes = [
        "Simulation only; see SPEC.md for the model and its limits.",
        "Identical seeded demand across policies: the same seed list "
        "was used for every policy within each scenario.",
        "Aggregates are mean / sample stdev / min / max over seeds; "
        "raw per-seed metrics are retained under each cell's 'runs'.",
        "Latency aggregates exclude runs that delivered nothing "
        "(undefined, not zero); see each aggregate's 'n'.",
    ]
    if len(seeds) < MIN_OFFICIAL_SEEDS:
        notes.append(
            "WARNING: only %d seed(s) used; the contract requires >= %d "
            "for official results. Treat this file as a smoke run."
            % (len(seeds), MIN_OFFICIAL_SEEDS)
        )
    missing_scenarios = [s for s in EXPECTED_SCENARIOS if s not in scenarios]
    if missing_scenarios:
        notes.append(
            "WARNING: contract scenarios not covered: %s."
            % ", ".join(missing_scenarios)
        )
    if missing_metrics:
        notes.append(
            "WARNING: some runs omitted contract metrics; see "
            "'missing_metrics'. Missing values were not replaced."
        )

    return {
        "schema_version": 1,
        "generated_by": "bench/bench.py",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "simulation_only": True,
        "core_source": core_source,
        "policies": policies,
        "scenarios": scenarios,
        "seeds": seeds,
        "seed_count": len(seeds),
        "ticks": ticks,
        "run_count": len(policies) * len(scenarios) * len(seeds),
        "missing_expected_scenarios": missing_scenarios,
        "missing_metrics": missing_metrics,
        "notes": notes,
        "results": results,
    }


def write_results(payload, out_path):
    """Write results JSON atomically (temp file in same dir + rename)."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    text = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, out_path)
    except OSError as exc:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise BenchError("could not write %s: %s" % (out_path, exc)) from exc
    return out_path


def _fmt(value):
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return "%.3f" % value
    return str(value)


def _agg_mean(cell, metric):
    entry = cell["aggregate"].get(metric)
    if isinstance(entry, dict) and "mean" in entry:
        return entry["mean"]
    return None


def format_summary(payload):
    """Human-readable table of headline aggregates (means over seeds)."""
    lines = [
        "Pneumatic Protocol benchmark (simulation only)",
        "policies=%s scenarios=%s seeds=%s runs=%d"
        % (
            ",".join(payload["policies"]),
            ",".join(payload["scenarios"]),
            ",".join(str(s) for s in payload["seeds"]),
            payload["run_count"],
        ),
        "",
        "%-20s %-12s %10s %10s %10s %12s %10s %10s"
        % ("policy", "scenario", "mean_lat", "p95_lat", "max_lat",
           "throughput", "delivered", "undeliv."),
    ]
    for policy in payload["policies"]:
        for scenario in payload["scenarios"]:
            cell = payload["results"][policy][scenario]
            lines.append(
                "%-20s %-12s %10s %10s %10s %12s %10s %10s"
                % (
                    policy,
                    scenario,
                    _fmt(_agg_mean(cell, "mean_latency")),
                    _fmt(_agg_mean(cell, "p95_latency")),
                    _fmt(_agg_mean(cell, "max_latency")),
                    _fmt(_agg_mean(cell, "throughput_per_tick")),
                    _fmt(_agg_mean(cell, "delivered")),
                    _fmt(_agg_mean(cell, "undelivered")),
                )
            )
    lines.append("")
    lines.append(
        "Means over %d seed(s); full aggregates and raw runs are in the "
        "results file. Latency is in ticks; n/a means undefined "
        "(e.g. nothing delivered), not zero." % payload["seed_count"]
    )
    return "\n".join(lines)


def _parse_int_list(text):
    try:
        values = [int(part.strip()) for part in text.split(",") if part.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError(
            "expected a comma-separated list of integers, got %r" % text
        )
    if not values:
        raise argparse.ArgumentTypeError("list must not be empty")
    return values


def _parse_str_list(text):
    values = [part.strip() for part in text.split(",") if part.strip()]
    if not values:
        raise argparse.ArgumentTypeError("list must not be empty")
    return values


def _positive_int(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer, got %r" % text)
    if value <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer, got %d" % value)
    return value


def build_parser():
    parser = argparse.ArgumentParser(
        prog="bench.py",
        description=(
            "Benchmark all policies x scenarios on identical seeded "
            "demand and write bench/results.json. Refuses (exit 2, "
            "nothing written) if the simulation core is absent."
        ),
    )
    parser.add_argument(
        "--seeds",
        type=_parse_int_list,
        default=list(DEFAULT_SEEDS),
        metavar="N,N,...",
        help="comma-separated seeds (default: "
        + ",".join(str(s) for s in DEFAULT_SEEDS)
        + "; contract requires >= %d for official results)"
        % MIN_OFFICIAL_SEEDS,
    )
    parser.add_argument(
        "--policies",
        type=_parse_str_list,
        default=None,
        metavar="P,P,...",
        help="comma-separated policies (default: those the core "
        "advertises, else %s)" % ",".join(DEFAULT_POLICIES),
    )
    parser.add_argument(
        "--scenarios",
        type=_parse_str_list,
        default=None,
        metavar="S,S,...",
        help="comma-separated scenarios (default: the core's SCENARIOS)",
    )
    parser.add_argument(
        "--ticks",
        type=_positive_int,
        default=None,
        metavar="N",
        help="tick cap per run (default: the core's own default)",
    )
    parser.add_argument(
        "--out",
        default=None,
        metavar="PATH",
        help="results path (default: bench/results.json in the repo, "
        "regardless of the current directory)",
    )
    return parser


def main(argv=None, core_loader=None, root=None):
    """Entry point. ``core_loader``/``root`` exist for tests."""
    args = build_parser().parse_args(argv)
    root = Path(root) if root is not None else repo_root()
    out_path = Path(args.out) if args.out else root / "bench" / "results.json"

    if args.policies is not None:
        unknown = [p for p in args.policies if p not in KNOWN_POLICIES]
        if unknown:
            print(
                "error: unknown policy name(s): %s (known: %s)"
                % (", ".join(unknown), ", ".join(KNOWN_POLICIES)),
                file=sys.stderr,
            )
            return 2

    loader = core_loader if core_loader is not None else (lambda: load_core(root))
    try:
        core = loader()
    except CoreAbsentError as exc:
        print("error: %s" % exc, file=sys.stderr)
        if out_path.exists():
            print(
                "note: existing %s left untouched; it was NOT regenerated."
                % out_path,
                file=sys.stderr,
            )
        return 2
    except CoreBrokenError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1

    policies = args.policies if args.policies is not None else core.policies
    scenarios = args.scenarios if args.scenarios is not None else core.scenarios

    if len(args.seeds) < MIN_OFFICIAL_SEEDS:
        print(
            "warning: %d seed(s) requested; contract requires >= %d for "
            "official results." % (len(args.seeds), MIN_OFFICIAL_SEEDS),
            file=sys.stderr,
        )

    try:
        payload = run_benchmark(
            core.simulate,
            policies,
            scenarios,
            args.seeds,
            ticks=args.ticks,
            core_source=core.source,
        )
        written = write_results(payload, out_path)
    except BenchError as exc:
        print("error: %s" % exc, file=sys.stderr)
        if out_path.exists():
            print(
                "note: existing %s left untouched; no partial results "
                "were written." % out_path,
                file=sys.stderr,
            )
        return 1

    print(format_summary(payload))
    print("wrote %s (%d runs)" % (written, payload["run_count"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
