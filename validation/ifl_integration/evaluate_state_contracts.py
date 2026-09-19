"""Run one fixed-first protocol for every registered state contract."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import platform
import random
import subprocess
import time
from pathlib import Path

from ifl_mcdc.evaluation import suite_hash

from .state_contract_registry import CONTRACTS, StateContract
from .state_contract_runner import ROOT, detects, execute, ifl_suite


HERE = Path(__file__).resolve().parent
OUT = HERE / "artifacts" / "state_contracts"
SEEDS = list(range(30))


def commit(contract: StateContract, version: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT / f"{contract.pair}-{version}",
        check=True, capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip()


def repository_source_hash(contract: StateContract, version: str) -> str:
    listing = subprocess.run(
        ["git", "ls-tree", "-r", "HEAD"], cwd=ROOT / f"{contract.pair}-{version}",
        check=True, capture_output=True,
    ).stdout
    return hashlib.sha256(listing).hexdigest()


def stable_hash(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=repr)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def wilson_interval(successes: int, total: int, z: float = 1.959963984540054) -> list[float]:
    if total == 0:
        return [0.0, 0.0]
    rate = successes / total
    denominator = 1 + z * z / total
    centre = (rate + z * z / (2 * total)) / denominator
    radius = z * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total)) / denominator
    return [centre - radius, centre + radius]


def exact_mcnemar_p(rescued: int, regressed: int) -> float:
    discordant = rescued + regressed
    if discordant == 0:
        return 1.0
    tail = sum(math.comb(discordant, index) for index in range(min(rescued, regressed) + 1))
    return min(1.0, 2.0 * tail / (2 ** discordant))


def baseline_suite(contract: StateContract, method: str, seed: int,
                   candidate_budget: int, suite_budget: int) -> tuple[list[dict], dict]:
    if method == "random":
        rng = random.Random(seed)
        candidates = [dict(rng.choice(contract.cases)) for _ in range(candidate_budget)]
    else:
        candidates = [dict(contract.boundary_cases[index % len(contract.boundary_cases)])
                      for index in range(candidate_budget)]
    suite: list[dict] = []
    seen: set[tuple[tuple[str, object], ...]] = set()
    for case in candidates:
        observation = execute(contract, "fixed", case)
        key = tuple(sorted(case.items()))
        if observation["status"] == "return" and key not in seen and len(suite) < suite_budget:
            seen.add(key)
            suite.append(case)
    return suite, {"candidate_executions": len(candidates),
                   "accepted_tests": len(suite)}


def evaluate(contract: StateContract) -> dict:
    actual_commits = {version: commit(contract, version) for version in ("fixed", "buggy")}
    expected_commits = {"fixed": contract.fixed_commit, "buggy": contract.buggy_commit}
    assert actual_commits == expected_commits, (contract.pair, actual_commits, expected_commits)
    source_hashes = {version: repository_source_hash(contract, version)
                     for version in ("fixed", "buggy")}
    generation_config = {
        "min_initial_random": 2, "max_iterations": 4,
        "loop_b_candidate_budget": 4, "max_candidate_executions": 4,
        "max_accepted_tests": 2, "max_no_progress_attempts": 4,
        "loop_b_guidance_mutants": 2, "loop_b_heldout_mutants": 1,
    }
    rows = []
    for seed in SEEDS:
        started = time.perf_counter()
        full, full_meta = ifl_suite(contract, seed, loop_b=True)
        assert full_meta["generation_version"] == "fixed"
        assert full_meta["buggy_feedback_used"] is False
        full_meta["generation_seconds"] = time.perf_counter() - started
        started = time.perf_counter()
        loop_a, loop_a_meta = ifl_suite(contract, seed, loop_b=False)
        assert loop_a_meta["generation_version"] == "fixed"
        assert loop_a_meta["buggy_feedback_used"] is False
        loop_a_meta["generation_seconds"] = time.perf_counter() - started
        differential = full_meta["differential_suite"]
        candidate_budget = full_meta["candidate_executions"]
        random_suite, random_meta = baseline_suite(
            contract, "random", seed, candidate_budget, len(full)
        )
        boundary_suite, boundary_meta = baseline_suite(
            contract, "boundary", seed, candidate_budget, len(full)
        )
        for method, suite, metadata in (
            ("ifl_regression_oracle", full, full_meta),
            ("ifl_differential", differential, full_meta),
            ("ifl_loop_a", loop_a, loop_a_meta),
            ("random", random_suite, random_meta),
            ("boundary", boundary_suite, boundary_meta),
        ):
            replay_started = time.perf_counter()
            detected, witnesses, replay = detects(contract, suite)
            elapsed = metadata.get("generation_seconds", 0.0) + (
                time.perf_counter() - replay_started
            )
            rows.append({"seed": seed, "method": method, "suite_size": len(suite),
                         "suite_id": suite_hash(suite),
                         "suite": suite, "detected": detected, "witnesses": witnesses,
                         **replay,
                         "elapsed_seconds": elapsed, "metadata": metadata})
    methods = {}
    for method in ("ifl_regression_oracle", "ifl_differential", "ifl_loop_a", "random", "boundary"):
        selected = [row for row in rows if row["method"] == method]
        methods[method] = {
            "detected_runs": sum(row["detected"] for row in selected),
            "runs": len(selected),
            "mean_suite_size": sum(row["suite_size"] for row in selected) / len(selected),
            "mean_candidate_executions": sum(
                row["metadata"].get("candidate_executions", row["suite_size"])
                for row in selected
            ) / len(selected),
        }
    full_by_seed = {row["seed"]: row for row in rows if row["method"] == "ifl_regression_oracle"}
    loop_a_by_seed = {row["seed"]: row for row in rows if row["method"] == "ifl_loop_a"}
    additions = [full_by_seed[seed]["suite_size"] - loop_a_by_seed[seed]["suite_size"]
                 for seed in SEEDS]
    loop_b_effect = {
        "incremental_detections": sum(
            full_by_seed[seed]["detected"] and not loop_a_by_seed[seed]["detected"]
            for seed in SEEDS
        ),
        "regressions": sum(
            loop_a_by_seed[seed]["detected"] and not full_by_seed[seed]["detected"]
            for seed in SEEDS
        ),
        "added_tests_total": sum(additions),
        "mean_added_tests": sum(additions) / len(additions),
    }
    paired = {
        "both_success": sum(full_by_seed[seed]["detected"] and loop_a_by_seed[seed]["detected"]
                            for seed in SEEDS),
        "rescued_seeds": loop_b_effect["incremental_detections"],
        "regressed_seeds": loop_b_effect["regressions"],
        "both_failed": sum(not full_by_seed[seed]["detected"] and
                           not loop_a_by_seed[seed]["detected"] for seed in SEEDS),
    }
    paired["exact_mcnemar_p_value"] = exact_mcnemar_p(
        paired["rescued_seeds"], paired["regressed_seeds"]
    )
    return {"pair": contract.pair, "fixed_commit": contract.fixed_commit,
            "buggy_commit": contract.buggy_commit, "oracle": contract.oracle,
            "fixed_source_hash": source_hashes["fixed"],
            "buggy_source_hash": source_hashes["buggy"],
            "oracle_version": "state-contract-v1",
            "generation_config_hash": stable_hash(generation_config),
            "generation_config": generation_config,
            "replay_environment": {"python": platform.python_version(),
                                   "platform": platform.platform()},
            "state_domain": contract.cases, "methods": methods,
            "loop_b_effect": loop_b_effect, "paired_analysis": paired, "runs": rows}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    contracts = [evaluate(contract) for contract in CONTRACTS.values()]
    real_bug_replay_evaluation = []
    for result in contracts:
        loop_a = result["methods"]["ifl_loop_a"]["detected_runs"]
        differential = result["methods"]["ifl_differential"]["detected_runs"]
        regression = result["methods"]["ifl_regression_oracle"]["detected_runs"]
        total = len(SEEDS)
        real_bug_replay_evaluation.append({
            "bug_pair_id": result["pair"], "total_seeds": total,
            "loop_a_successes": loop_a,
            "differential_v1_successes": differential,
            "regression_v1_successes": regression,
            "specification_oracle_successes": None,
            "specification_oracle_status": "NOT_EVALUATED",
            "loop_a_success_rate": loop_a / total,
            "regression_v1_success_rate": regression / total,
            "loop_a_wilson_95_ci": wilson_interval(loop_a, total),
            "regression_v1_wilson_95_ci": wilson_interval(regression, total),
            "paired_analysis": result["paired_analysis"],
        })
    report = {
        "protocol": {"fixed_first": True, "seeds": SEEDS,
                     "buggy_feedback_used_for_generation": False,
                     "methods": ["ifl_regression_oracle", "ifl_differential",
                                 "ifl_loop_a", "random", "boundary"],
                     "candidate_budget_matched_to": "ifl_regression_oracle_per_seed",
                     "suite_budget_matched_to": "ifl_regression_oracle_per_seed",
                     "baseline_acceptance": "fixed PASS and non-duplicate"},
        "contracts": contracts,
        "guidance_mutation_results": {
            "status": "SEPARATE_DOMAIN",
            "source": "per-run Evidence Store; not aggregated with real-bug seed counts",
        },
        "heldout_mutation_results": {
            "status": "SEPARATE_DOMAIN",
            "source": "IFL API heldout_mutation_evaluation; not aggregated with real-bug seed counts",
        },
        "real_bug_replay_evaluation": real_bug_replay_evaluation,
        "scope": "Registered retrospective historical bugs; deterministic MockLLM backend.",
    }
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (OUT / "per_seed.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=[
            "bug_pair_id", "seed", "fault_set", "baseline_suite_id", "enhanced_suite_id",
            "fixed_result", "buggy_result", "v0_detected", "differential_detected",
            "regression_oracle_detected", "spec_oracle_detected", "added_tests",
            "fixed_source_hash", "buggy_source_hash", "oracle_version",
            "generation_config_hash", "split_manifest_id", "candidate_budget",
            "accepted_test_budget", "replay_environment", "stop_reason",
            "candidate_executions", "elapsed_seconds",
        ])
        writer.writeheader()
        for result in contracts:
            by_method = {(row["seed"], row["method"]): row for row in result["runs"]}
            for seed in SEEDS:
                v0 = by_method[(seed, "ifl_loop_a")]
                differential = by_method[(seed, "ifl_differential")]
                regression = by_method[(seed, "ifl_regression_oracle")]
                writer.writerow({
                    "bug_pair_id": result["pair"], "seed": seed,
                    "fault_set": f"real_bug_fix_pair:{result['pair']}",
                    "baseline_suite_id": v0["suite_id"],
                    "enhanced_suite_id": regression["suite_id"],
                    "fixed_result": regression["fixed_result"],
                    "buggy_result": regression["buggy_result"],
                    "v0_detected": int(v0["detected"]),
                    "differential_detected": int(differential["detected"]),
                    "regression_oracle_detected": int(regression["detected"]),
                    "spec_oracle_detected": "NOT_EVALUATED",
                    "added_tests": regression["suite_size"] - v0["suite_size"],
                    "fixed_source_hash": result["fixed_source_hash"],
                    "buggy_source_hash": result["buggy_source_hash"],
                    "oracle_version": result["oracle_version"],
                    "generation_config_hash": result["generation_config_hash"],
                    "split_manifest_id": stable_hash(
                        regression["metadata"].get("mutant_manifest", {})
                    ),
                    "candidate_budget": result["generation_config"]["max_candidate_executions"],
                    "accepted_test_budget": result["generation_config"]["max_accepted_tests"],
                    "replay_environment": json.dumps(
                        result["replay_environment"], sort_keys=True
                    ),
                    "stop_reason": regression["metadata"].get("stop_reason", "completed"),
                    "candidate_executions": regression["metadata"]["candidate_executions"],
                    "elapsed_seconds": f"{regression['elapsed_seconds']:.6f}",
                })
    lines = ["# Registered state-contract evaluation", "",
             "Suites are generated on each fixed commit and replayed unchanged on its buggy commit.", "",
             "## Guidance Mutation Results", "",
             "Guidance mutation evidence is stored per run and is not aggregated with the 30-seed real-bug counts.", "",
             "## Held-out Mutation Results", "",
             "Held-out mutation results are exposed separately by the IFL API under `heldout_mutation_evaluation`.", "",
             "## Historical Real Bug-Fix Replay Results", "",
             "| Pair | Loop A | Differential V1 | Regression V1 | Specification V1 | Loop A rate | Regression rate |",
             "| --- | ---: | ---: | ---: | --- | ---: | ---: |"]
    for item in real_bug_replay_evaluation:
        lines.append(
            f"| {item['bug_pair_id']} | {item['loop_a_successes']}/{item['total_seeds']} | "
            f"{item['differential_v1_successes']}/{item['total_seeds']} | "
            f"{item['regression_v1_successes']}/{item['total_seeds']} | NOT_EVALUATED | "
            f"{item['loop_a_success_rate']:.4f} | {item['regression_v1_success_rate']:.4f} |"
        )
    lines += ["", "### Method and budget comparison", "",
              "| Pair | Method | Detected runs | Total runs | Mean suite size | Mean candidates |",
              "| --- | --- | --- | --- | --- | --- |"]
    for result in contracts:
        for method, row in result["methods"].items():
            lines.append(f"| {result['pair']} | {method} | {row['detected_runs']} | "
                         f"{row['runs']} | {row['mean_suite_size']:.2f} | "
                         f"{row['mean_candidate_executions']:.2f} |")
    lines += ["", "## Loop B paired incremental effect", "",
              "Each row compares `ifl_regression_oracle` with `ifl_loop_a` at the same seed.", "",
              "| Pair | Additional detections | Regressions | Added tests | Mean added tests |",
              "| --- | --- | --- | --- | --- |"]
    for result in contracts:
        effect = result["loop_b_effect"]
        lines.append(f"| {result['pair']} | {effect['incremental_detections']} | "
                     f"{effect['regressions']} | {effect['added_tests_total']} | "
                     f"{effect['mean_added_tests']:.2f} |")
    lines += ["", "## Paired seed analysis", "",
              "| Pair | Both success | Rescued | Regressed | Both failed | Exact McNemar p |",
              "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for result in contracts:
        paired = result["paired_analysis"]
        lines.append(f"| {result['pair']} | {paired['both_success']} | "
                     f"{paired['rescued_seeds']} | {paired['regressed_seeds']} | "
                     f"{paired['both_failed']} | {paired['exact_mcnemar_p_value']:.4f} |")
    lines += [
        "", "## Evidence semantics", "",
        "- These totals count successful seed runs against one historical fixed/buggy pair; "
        "they are not counts of Guidance or Held-out Mutants.",
        "- `ifl_differential` contains stable tests that distinguish fixed and buggy behavior.",
        "- `ifl_regression_oracle` contains tests with a generated regression assertion that "
        "passes on the fixed version and fails on the historical buggy version during replay.",
        "- A regression assertion preserves the fixed program's behavior; it is not evidence "
        "that the behavior is correct according to an external specification.",
        "- Equal differential and regression-oracle counts mean every observed difference in "
        "this run was converted into a stable replayable assertion; the evidence categories "
        "remain distinct.",
        "- Specification-oracle detection is `NOT_EVALUATED`, rather than zero, because this "
        "run has no sufficient independent property Oracle.",
        "", "## Interpretation", "",
        "Tqdm-3 and Tqdm-6 are saturated by Loop A, so they test preservation rather than "
        "incremental Loop B effectiveness. On Tqdm-9, Loop B increases regression-oracle "
        "detections from 26/30 to 28/30 with no regressions. Boundary also reaches 28/30 "
        "under the matched budget, so this experiment demonstrates a working compensation "
        "path but does not establish superiority over Boundary. The paired exact McNemar "
        "p-value is 0.5, so this single-pair result is not statistically significant.",
        "", report["scope"], "",
    ]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({item["pair"]: item["methods"] for item in contracts}))


if __name__ == "__main__":
    main()
