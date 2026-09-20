"""Freeze and run the six-benchmark Loop B v2 retrospective reconstruction."""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.metadata
import json
import os
import random
import statistics
import time
from collections import Counter, defaultdict
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.evaluation import suite_hash
from ifl_mcdc.layer1.ast_parser import ASTParser
from ifl_mcdc.layer1.coverage_engine import MCDCCoverageEngine
from ifl_mcdc.layer2.mutant_registry import split_mutants
from ifl_mcdc.layer2.mutation_loop import Mutant, build_predicate_registry
from ifl_mcdc.layer2.predicate_operators import InputContract
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend, OpenAIBackend
from ifl_mcdc.orchestrator import IFLOrchestrator

from .retrospective_benchmark_prepare import (
    BENCHMARKS,
    HISTORICAL_COMMIT,
    HISTORICAL_REMOTE,
    SOURCE_PATHS,
    canonical_hash,
    git_show,
    historical_configs,
)


ROOT = Path(__file__).resolve().parents[2]
SEEDS = (7, 19, 43)
MODEL = "gpt-4.1-mini"
SPLIT_SEED = 20260920
ADDITIONAL_TEST_BUDGET = 3
CANDIDATE_BUDGET = 8
TOOL_FILES = (
    "ifl_mcdc/config.py",
    "ifl_mcdc/evaluation.py",
    "ifl_mcdc/orchestrator.py",
    "ifl_mcdc/layer1/ast_parser.py",
    "ifl_mcdc/layer2/candidate_planner.py",
    "ifl_mcdc/layer2/evidence_gate.py",
    "ifl_mcdc/layer2/mutant_registry.py",
    "ifl_mcdc/layer2/mutation_loop.py",
    "ifl_mcdc/layer2/predicate_operators.py",
    "validation/ifl_integration/retrospective_benchmark_rebuild.py",
)


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=repr) + "\n",
                    encoding="utf-8")


def _load_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def _public(case: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in case.items() if not key.startswith("__")}


def _outcome(source: str, function: str, case: dict[str, object]) -> tuple[str, str, str]:
    namespace: dict[str, object] = {}
    try:
        exec(compile(source, "<retrospective>", "exec"), namespace)  # noqa: S102
        value = namespace[function](**_public(case))  # type: ignore[operator]
        if type(value) not in (bool, int, float, str, type(None)):
            return "unsupported", type(value).__name__, repr(value)
        return "return", type(value).__name__, repr(value)
    except Exception as exc:  # evidence, not control flow
        return "exception", type(exc).__name__, repr(exc)


def _with_oracles(source: str, function: str,
                  cases: list[dict[str, object]]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for raw in cases:
        case = _public(raw)
        outcome = _outcome(source, function, case)
        if outcome[0] != "return":
            continue
        row = {**case, "__oracle": {
            "kind": "original_output_snapshot",
            "expected_status": outcome[0],
            "expected_type": outcome[1],
            "expected_value_repr": outcome[2],
        }}
        if raw.get("__target_evidence") is not None:
            row["__target_evidence"] = raw["__target_evidence"]
        key = json.dumps(row, sort_keys=True, default=repr)
        if key not in seen:
            result.append(row)
            seen.add(key)
    return result


def _kills(source: str, function: str, mutant: Mutant,
           case: dict[str, object]) -> bool:
    original = _outcome(source, function, case)
    mutated = _outcome(mutant.source, function, case)
    return original[0] == "return" and original != mutated


def _score_suite(source: str, function: str, suite: list[dict[str, object]],
                 mutants: list[Mutant]) -> tuple[int, list[str]]:
    killed = [mutant.mutant_id for mutant in mutants
              if any(_kills(source, function, mutant, case) for case in suite)]
    return len(killed), killed


def _observed_mcdc(path: Path, config: IFLConfig,
                   suite: list[dict[str, object]]) -> float:
    subject = IFLOrchestrator(config, MockLLMBackend([]))
    decisions, runtime, log = subject._prepare(path)
    for case in suite:
        subject._run_test(runtime, _public(case), log)
    engine = MCDCCoverageEngine()
    matrices = [engine.build_matrix(decision.condition_set, log) for decision in decisions]
    total = sum(2 * matrix.k for matrix in matrices)
    covered = sum(len(matrix._covered) for matrix in matrices)
    return covered / total if total else 0.0


def _boundary_suite(source: str, function: str, baseline: list[dict[str, object]],
                    types: dict[str, str], bounds: dict[str, list[int]], seed: int,
                    limit: int) -> tuple[list[dict[str, object]], int]:
    template = _public(baseline[0]) if baseline else {
        name: (False if kind == "bool" else int(sum(bounds.get(name, [0, 10])) / 2))
        for name, kind in types.items()
    }
    candidates: list[dict[str, object]] = []
    for name, kind in types.items():
        values: list[object] = [False, True] if kind == "bool" else list(bounds.get(name, [0, 1]))
        for value in values:
            candidates.append({**template, name: value})
    random.Random(seed).shuffle(candidates)
    existing = {json.dumps(_public(case), sort_keys=True) for case in baseline}
    additions: list[dict[str, object]] = []
    evaluated = 0
    for candidate in candidates:
        if evaluated >= CANDIDATE_BUDGET or len(additions) >= limit:
            break
        evaluated += 1
        key = json.dumps(candidate, sort_keys=True)
        if key in existing or _outcome(source, function, candidate)[0] != "return":
            continue
        additions.append(candidate)
        existing.add(key)
    return _with_oracles(source, function, baseline + additions), evaluated


def _llm_prompt(source: str, function: str, types: dict[str, str],
                bounds: dict[str, list[int]], previous: list[dict[str, object]]) -> str:
    return (
        "Generate one new test input for the Python function below. Return exactly one JSON object "
        "with every argument and no explanation. Respect the types and inclusive integer bounds. "
        "Prefer a case different from previous cases.\n"
        f"Function: {function}\nTypes: {json.dumps(types)}\nBounds: {json.dumps(bounds)}\n"
        f"Previous: {json.dumps(previous[-6:])}\nSource:\n{source}"
    )


def _llm_only(source: str, function: str, types: dict[str, str],
              bounds: dict[str, list[int]], iterations: int,
              api_key: str) -> tuple[list[dict[str, object]], dict[str, object]]:
    config = IFLConfig(_env_file=None, func_name=function, domain_types=types,
                       domain_bounds=bounds)
    backend = OpenAIBackend(MODEL, api_key, 0.0)
    cases: list[dict[str, object]] = []
    seen: set[str] = set()
    tokens = calls = failures = 0
    started = time.monotonic()
    for _ in range(iterations):
        calls += 1
        try:
            raw = backend.complete(_llm_prompt(source, function, types, bounds, cases))
            data, _ = IFLOrchestrator(config, MockLLMBackend([])).sampler._parse_json(raw)
            if data is None or not config.domain_validator.validate(json.dumps(data)).passed:
                failures += 1
                continue
            clean = {key: data[key] for key in types if key in data}
            if len(clean) != len(types):
                failures += 1
                continue
            key = json.dumps(clean, sort_keys=True)
            if key not in seen:
                cases.append(clean)
                seen.add(key)
            if backend.last_usage:
                tokens += sum(backend.last_usage.values())
        except Exception:
            failures += 1
    return _with_oracles(source, function, cases), {
        "candidate_executions": calls, "accepted_tests": len(cases),
        "tokens": tokens, "failures": failures,
        "runtime_seconds": time.monotonic() - started,
    }


def _config(row: dict[str, object], seed: int, telemetry: Path,
            api_key: str, guidance: int, heldout: int) -> IFLConfig:
    return IFLConfig(
        _env_file=None, func_name=str(row["func_name"]),
        func_signature=str(row["func_signature"]),
        domain_types=dict(row["domain_types"]), domain_bounds=dict(row["domain_bounds"]),
        preceding_direction=str(row.get("preceding_direction", "sequential")),
        max_iterations=int(row["max_iter_ifl"]), min_initial_random=6,
        llm_provider="openai", llm_model=MODEL, llm_api_key=api_key,
        llm_temperature=0.0, llm_retry_delay=0,
        loop_b_enabled=True, loop_b_guidance_mutants=guidance,
        loop_b_heldout_mutants=heldout, loop_b_candidate_budget=CANDIDATE_BUDGET,
        max_candidate_executions=CANDIDATE_BUDGET,
        max_accepted_tests=ADDITIONAL_TEST_BUDGET,
        max_no_progress_attempts=CANDIDATE_BUDGET, per_test_timeout=45,
        # Candidate randomness is seeded explicitly per run.  This field belongs
        # to the frozen mutant split and must remain identical across runs.
        random_seed=SPLIT_SEED, oracle_version="original-output-snapshot-v1",
        loop_b_telemetry_path=str(telemetry.resolve()),
        loop_b_telemetry_pair_id=str(row["name"]), loop_b_telemetry_seed=seed,
    )


def freeze(output: Path) -> None:
    if output.exists():
        raise SystemExit("REBUILD_OUTPUT_ALREADY_EXISTS")
    output.mkdir(parents=True)
    sources = output / "sources"
    sources.mkdir()
    configs = historical_configs()
    inventory: list[dict[str, object]] = []
    pools: list[dict[str, object]] = []
    splits: list[dict[str, object]] = []
    for benchmark in BENCHMARKS:
        row = dict(configs[benchmark])
        source = git_show(SOURCE_PATHS[benchmark])
        path = sources / f"{benchmark}.py"
        path.write_bytes(source.encode("utf-8"))
        decisions = ASTParser().parse_file(path)
        contract = InputContract(types=dict(row["domain_types"]),
                                 bounds=dict(row.get("domain_bounds", {})))
        mutants, predicates = build_predicate_registry(
            source, decisions, contract, 10_000, str(row["func_name"])
        )
        guidance_count = (len(mutants) + 1) // 2
        heldout_count = len(mutants) - guidance_count
        guidance, heldout, split = split_mutants(
            source, mutants, guidance_count, heldout_count, SPLIT_SEED
        )
        inventory.append({
            "benchmark_id": benchmark, "target_function": row["func_name"],
            "source_path": path.relative_to(output).as_posix(),
            "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
            "input_contract": {"types": row["domain_types"],
                               "bounds": row.get("domain_bounds", {})},
            "loop_a_max_iterations": row["max_iter_ifl"],
            "llm_only_iterations": row["b_iters"],
            "predicate_inventory": predicates,
            "valid_mutants": len(mutants), "guidance_mutants": len(guidance),
            "heldout_mutants": len(heldout),
        })
        pools.append({"benchmark_id": benchmark, "mutants": [
            {"mutant_id": mutant.mutant_id, "operator": mutant.operator_id,
             "ast_span": list(mutant.target_source_span),
             "function": mutant.function_id,
             "decision_id": mutant.mapped_decision_id,
             "condition_id": mutant.mapped_condition_id,
             "mapping_status": mutant.mapping_status,
             "original_predicate": mutant.original_expression,
             "mutated_predicate": mutant.mutated_expression}
            for mutant in mutants
        ]})
        splits.append({"benchmark_id": benchmark, **split.to_dict()})
    inventory_doc = {"version": "contemporary-reconstruction-v2",
                     "historical_remote": HISTORICAL_REMOTE,
                     "historical_source_commit": HISTORICAL_COMMIT,
                     "benchmarks": inventory}
    inventory_doc["checksum"] = canonical_hash(inventory_doc)
    pool_doc = {"version": "current-loop-b-v2-pool", "benchmarks": pools}
    pool_doc["checksum"] = canonical_hash(pool_doc)
    split_doc = {"version": "current-loop-b-v2-split", "seed": SPLIT_SEED,
                 "algorithm": "repository split_mutants seeded shuffle",
                 "heldout_feedback_allowed": False, "benchmarks": splits}
    split_doc["checksum"] = canonical_hash(split_doc)
    commit = os.popen("git rev-parse HEAD").read().strip()
    tool_hashes = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                   for name in TOOL_FILES}
    dependencies = {}
    for package in ("openai", "pydantic", "z3-solver"):
        try:
            dependencies[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            dependencies[package] = None
    manifest = {
        "status": "FROZEN", "execution_status": "READY",
        "protocol_version": "loop-b-v2-retrospective-rebuild-v2",
        "study_type": "development/retrospective contemporary reconstruction",
        "reuses_original_results": False, "external_validation_claim_allowed": False,
        "historical_source_commit": HISTORICAL_COMMIT, "tool_commit": commit,
        "tool_source_hashes": tool_hashes, "dependencies": dependencies,
        "model": {"provider": "openai", "name": MODEL, "temperature": 0.0},
        "methods": ["llm_only", "loop_a", "loop_a_boundary", "loop_a_loop_b_v2"],
        "seeds": list(SEEDS),
        "budget": {"max_additional_tests": ADDITIONAL_TEST_BUDGET,
                   "max_candidate_evaluations": CANDIDATE_BUDGET,
                   "runtime_timeout_seconds": 45,
                   "same_for_boundary_and_loop_b_v2": True},
        "oracle": {"kind": "original_output_snapshot", "fixed_must_pass": True,
                   "kill": "Original PASS and Mutant FAIL",
                   "output_difference_alone_is_kill": False},
        "coverage_metric": "observed unique-cause directional MC/DC; denominator 2k",
        "heldout_policy": "loaded only after all four suites are frozen",
        "inventory_checksum": inventory_doc["checksum"],
        "mutant_pool_checksum": pool_doc["checksum"],
        "mutant_split_checksum": split_doc["checksum"],
        "benchmarks": [{key: row[key] for key in (
            "benchmark_id", "source_sha256", "valid_mutants",
            "guidance_mutants", "heldout_mutants")}
            for row in inventory],
        "experiment_started": False,
    }
    manifest["manifest_sha256"] = canonical_hash(manifest)
    _write_json(output / "benchmark_inventory.json", inventory_doc)
    _write_json(output / "mutant_pool.json", pool_doc)
    _write_json(output / "mutant_split_manifest.json", split_doc)
    _write_json(output / "retrospective_manifest.frozen.json", manifest)
    print(json.dumps({"status": "FROZEN_READY", "manifest_sha256":
                      manifest["manifest_sha256"], "benchmarks": len(BENCHMARKS)}, indent=2))


def _verify_frozen(root: Path) -> dict[str, object]:
    manifest = _load_json(root / "retrospective_manifest.frozen.json")
    assert isinstance(manifest, dict)
    expected = manifest["manifest_sha256"]
    body = dict(manifest)
    del body["manifest_sha256"]
    if canonical_hash(body) != expected or manifest["status"] != "FROZEN":
        raise RuntimeError("FROZEN_MANIFEST_CHECKSUM_FAILED")
    for name, digest in manifest["tool_source_hashes"].items():
        if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != digest:
            raise RuntimeError(f"FROZEN_TOOL_CHANGED:{name}")
    return manifest


def _mutants(root: Path, benchmark: str, row: dict[str, object], source: str,
             split_seed: int) -> tuple[list[Mutant], list[Mutant], list[Mutant]]:
    path = root / "sources" / f"{benchmark}.py"
    decisions = ASTParser().parse_file(path)
    contract = InputContract(types=dict(row["domain_types"]),
                             bounds=dict(row.get("domain_bounds", {})))
    all_mutants, _ = build_predicate_registry(source, decisions, contract, 10_000,
                                               str(row["func_name"]))
    guidance_count = (len(all_mutants) + 1) // 2
    guidance, heldout, _ = split_mutants(
        source, all_mutants, guidance_count, len(all_mutants) - guidance_count, split_seed
    )
    return all_mutants, guidance, heldout


def run(root: Path, output: Path) -> None:
    manifest = _verify_frozen(root)
    if output.exists():
        raise SystemExit("REBUILD_RESULTS_ALREADY_EXIST")
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY_MISSING")
    output.mkdir(parents=True)
    events_dir = output / "candidate_events"
    events_dir.mkdir()
    configs = historical_configs()
    per_seed: list[dict[str, object]] = []
    funnel_rows: list[dict[str, object]] = []
    operator_rows: list[dict[str, object]] = []
    run_started = time.monotonic()
    for benchmark in BENCHMARKS:
        row = dict(configs[benchmark])
        path = root / "sources" / f"{benchmark}.py"
        source = path.read_text(encoding="utf-8")
        all_mutants, guidance, heldout = _mutants(root, benchmark, row, source, SPLIT_SEED)
        for seed in manifest["seeds"]:
            telemetry = events_dir / f"{benchmark}_{seed}.jsonl"
            config = _config(row, int(seed), telemetry, api_key,
                             len(guidance), len(heldout))
            random.seed(seed)
            loop_started = time.monotonic()
            result = IFLOrchestrator(config, OpenAIBackend(MODEL, api_key, 0.0)).run(path)
            loop_runtime = time.monotonic() - loop_started
            baseline_raw = result.independent_evaluation["frozen_baseline"]["test_cases"]
            baseline = _with_oracles(source, str(row["func_name"]), baseline_raw)
            enhanced = _with_oracles(source, str(row["func_name"]),
                                     result.enhanced_oracle_suite)
            boundary, boundary_evaluations = _boundary_suite(
                source, str(row["func_name"]), baseline,
                dict(row["domain_types"]), dict(row.get("domain_bounds", {})),
                int(seed), ADDITIONAL_TEST_BUDGET,
            )
            llm, llm_cost = _llm_only(
                source, str(row["func_name"]), dict(row["domain_types"]),
                dict(row.get("domain_bounds", {})), int(row["b_iters"]), api_key,
            )
            suites = {"llm_only": llm, "loop_a": baseline,
                      "loop_a_boundary": boundary, "loop_a_loop_b_v2": enhanced}
            costs = {
                "llm_only": llm_cost,
                "loop_a": {"candidate_executions": result.budget.get("loop_a_candidate_executions", 0),
                           "accepted_tests": len(baseline), "tokens": result.total_tokens,
                           "runtime_seconds": loop_runtime},
                "loop_a_boundary": {"candidate_executions": boundary_evaluations,
                                    "accepted_tests": len(boundary) - len(baseline),
                                    "tokens": result.total_tokens,
                                    "runtime_seconds": loop_runtime},
                "loop_a_loop_b_v2": {"candidate_executions": result.loop_b_evidence.get("budget", {}).get("candidate_executions", 0),
                                     "accepted_tests": len(enhanced) - len(baseline),
                                     "tokens": result.total_tokens,
                                     "runtime_seconds": loop_runtime},
            }
            # All generation is complete before this held-out loop starts.
            for method, suite in suites.items():
                heldout_kills, killed_ids = _score_suite(
                    source, str(row["func_name"]), suite, heldout
                )
                guidance_kills, _ = _score_suite(
                    source, str(row["func_name"]), suite, guidance
                )
                per_seed.append({
                    "benchmark_id": benchmark, "seed": seed, "method": method,
                    "suite_size": len(suite), "suite_hash": suite_hash(suite),
                    "mcdc_coverage": _observed_mcdc(path, config, suite),
                    "guidance_total": len(guidance), "guidance_kills": guidance_kills,
                    "heldout_total": len(heldout), "heldout_kills": heldout_kills,
                    "heldout_mutation_score": heldout_kills / len(heldout) if heldout else None,
                    "candidate_executions": costs[method].get("candidate_executions", 0),
                    "accepted_tests": costs[method].get("accepted_tests", 0),
                    "tokens": costs[method].get("tokens", 0),
                    "runtime_seconds": costs[method].get("runtime_seconds", 0),
                    "stopping_reason": result.loop_b_evidence.get("budget", {}).get("stop_reason")
                    if method == "loop_a_loop_b_v2" else "COMPLETED",
                    "heldout_killed_ids": ";".join(killed_ids),
                })
                for mutant in heldout:
                    operator_rows.append({"benchmark_id": benchmark, "seed": seed,
                                          "method": method, "mutant_id": mutant.mutant_id,
                                          "operator": mutant.operator_id,
                                          "killed": mutant.mutant_id in killed_ids})
            events = [json.loads(line) for line in telemetry.read_text(encoding="utf-8").splitlines() if line]
            evaluated = [event for event in events if event.get("event") == "candidate_evaluated"]
            guidance_rows = result.loop_b_evidence.get("guidance", [])
            funnel_rows.append({
                "benchmark_id": benchmark, "seed": seed,
                "total_valid_mutants": len(all_mutants),
                "baseline_killed": sum(item.get("baseline_killed") is True for item in guidance_rows),
                "baseline_survivors": sum(item.get("baseline_killed") is False for item in guidance_rows),
                "supported_mapped_survivors": sum(item.get("baseline_killed") is False and item.get("mapping_status") == "MAPPED" for item in guidance_rows),
                "planner_invocations": sum(item.get("baseline_killed") is False and item.get("mapping_status") == "MAPPED" for item in guidance_rows),
                "candidates_generated": sum(event.get("event") == "candidate_generated" for event in events),
                "domain_valid": sum(event.get("domain_verdict") == "VALID" for event in evaluated),
                "fixed_pass": sum(event.get("fixed_execution_status") == "return" for event in evaluated),
                "nonduplicate": sum(event.get("duplicate_input") is False for event in evaluated),
                "mutant_sensitive": sum(event.get("infected") is True for event in evaluated),
                "output_different": sum(event.get("output_different") is True for event in evaluated),
                "assertion_created": sum(event.get("assertion_created") is True for event in evaluated),
                "guidance_mutants_killed": sum(item.get("accepted_test") is not None for item in guidance_rows),
                "accepted_tests": result.loop_b_evidence.get("accepted_count", 0),
                "suite_hash_changed": suite_hash(enhanced) != suite_hash(baseline),
                "stopping_reason": result.loop_b_evidence.get("budget", {}).get("stop_reason"),
            })
            _write_json(output / f"checkpoint_{benchmark}_{seed}.json", {
                "benchmark_id": benchmark, "seed": seed,
                "rows": [item for item in per_seed
                         if item["benchmark_id"] == benchmark and item["seed"] == seed],
                "funnel": funnel_rows[-1],
            })
    fields = list(per_seed[0])
    with (output / "per_seed.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(per_seed)
    grouped: dict[str, dict[str, list[dict[str, object]]]] = defaultdict(lambda: defaultdict(list))
    for item in per_seed:
        grouped[str(item["benchmark_id"])][str(item["method"])].append(item)
    per_benchmark: list[dict[str, object]] = []
    for benchmark, methods in grouped.items():
        summaries = {}
        for method, rows in methods.items():
            summaries[method] = {
                "runs": len(rows), "mean_mcdc_coverage": statistics.mean(float(r["mcdc_coverage"]) for r in rows),
                "heldout_kills_total_across_seeds": sum(int(r["heldout_kills"]) for r in rows),
                "heldout_total_across_seeds": sum(int(r["heldout_total"]) for r in rows),
                "mean_suite_size": statistics.mean(int(r["suite_size"]) for r in rows),
                "candidate_executions": sum(int(r["candidate_executions"]) for r in rows),
                "runtime_seconds": sum(float(r["runtime_seconds"]) for r in rows),
            }
        summaries["heldout_incremental_kills_loop_b_minus_loop_a"] = (
            summaries["loop_a_loop_b_v2"]["heldout_kills_total_across_seeds"]
            - summaries["loop_a"]["heldout_kills_total_across_seeds"]
        )
        per_benchmark.append({"benchmark_id": benchmark, "methods": summaries})
    heldout = [{key: row[key] for key in (
        "benchmark_id", "seed", "method", "heldout_total", "heldout_kills",
        "heldout_mutation_score", "suite_size", "candidate_executions",
        "runtime_seconds", "accepted_tests")}
        for row in per_seed]
    op_summary: dict[str, dict[str, dict[str, int]]] = defaultdict(lambda: defaultdict(lambda: {"evaluated": 0, "killed": 0}))
    for item in operator_rows:
        cell = op_summary[str(item["operator"])][str(item["method"])]
        cell["evaluated"] += 1
        cell["killed"] += int(bool(item["killed"]))
    aggregate = {
        "protocol_version": manifest["protocol_version"], "benchmarks": len(BENCHMARKS),
        "seeds_per_benchmark": len(manifest["seeds"]), "runs_per_method": len(BENCHMARKS) * len(manifest["seeds"]),
        "elapsed_seconds": time.monotonic() - run_started,
        "scope": "development/retrospective contemporary reconstruction; not external validation",
    }
    _write_json(output / "per_benchmark.json", per_benchmark)
    _write_json(output / "candidate_funnel.json", funnel_rows)
    _write_json(output / "heldout_comparison.json", heldout)
    _write_json(output / "operator_analysis.json", op_summary)
    _write_json(output / "aggregate.json", aggregate)
    lines = ["# Loop B v2 retrospective reconstruction", "",
             "All four methods were regenerated with the frozen contemporary protocol. These are development/retrospective results, not the original paper measurements or new external validation.", "",
             "| Benchmark | LLM-only held-out | Loop A held-out | Boundary held-out | Loop B v2 held-out | Incremental vs Loop A |",
             "|---|---:|---:|---:|---:|---:|"]
    for item in per_benchmark:
        methods = item["methods"]
        lines.append(f"| {item['benchmark_id']} | {methods['llm_only']['heldout_kills_total_across_seeds']} | {methods['loop_a']['heldout_kills_total_across_seeds']} | {methods['loop_a_boundary']['heldout_kills_total_across_seeds']} | {methods['loop_a_loop_b_v2']['heldout_kills_total_across_seeds']} | {methods['heldout_incremental_kills_loop_b_minus_loop_a']:+d} |")
    lines += ["", "Held-out totals above sum paired seed runs; they are not counts of independent bugs.", "",
              "See `candidate_funnel.json`, `heldout_comparison.json`, and `operator_analysis.json` for the evidence needed to answer the nine study questions.", ""]
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"status": "COMPLETED", **aggregate}, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    freeze_parser = sub.add_parser("freeze")
    freeze_parser.add_argument("--output", type=Path, required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--root", type=Path, required=True)
    run_parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "freeze":
        freeze(args.output)
    else:
        run(args.root, args.output)


if __name__ == "__main__":
    main()
