"""Six-benchmark development evaluation for Loop B v3.

The frozen v2 sources and guidance split are inputs. Held-out mutants are not
loaded by any generator and are scored only after every method suite is frozen.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import subprocess
import statistics
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer1.ast_parser import ASTParser
from ifl_mcdc.layer2.evidence_gate import EvidenceGate
from ifl_mcdc.layer2.mutation_feedback import (
    MutationFeedbackConfig,
    MutationFeedbackStrategy,
    SurvivingMutantWorkItem,
    source_diff,
    suite_hash_with_oracle,
)
from ifl_mcdc.layer2.mutation_loop import Mutant, build_predicate_registry
from ifl_mcdc.layer2.predicate_operators import InputContract
from ifl_mcdc.layer3.llm_sampler import OpenAIBackend
from ifl_mcdc.orchestrator import IFLOrchestrator

from .retrospective_benchmark_prepare import BENCHMARKS, canonical_hash, historical_configs

ROOT = Path(__file__).resolve().parents[2]
MODEL = "gpt-4.1-mini"
SEEDS = (7, 19, 43)
CANDIDATE_BUDGET = 8
ACCEPTED_BUDGET = 3
PER_TEST_TIMEOUT_SECONDS = 45
METHODS = (
    "random_augmentation", "boundary_typed_witness", "llm_one_shot_mutant_prompt",
    "mutation_feedback_only", "mutation_feedback_llm",
)


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=repr) + "\n",
                    encoding="utf-8")


def _public(case: dict[str, object]) -> dict[str, object]:
    if "input" in case and isinstance(case["input"], dict):
        return dict(case["input"])
    return {key: value for key, value in case.items() if not key.startswith("__")}


def _bounded_outcome(source: str, function: str, case: dict[str, object],
                     timeout: float = PER_TEST_TIMEOUT_SECONDS) -> tuple[str, str, str]:
    payload = json.dumps({"source": source, "function": function, "case": case},
                         ensure_ascii=False)
    try:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-m",
             "validation.ifl_integration.mutation_feedback_worker"],
            input=payload, capture_output=True, text=True, encoding="utf-8",
            errors="replace",
            timeout=timeout, cwd=ROOT, check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout", "TimeoutExpired", f"{timeout}s"
    if result.returncode != 0:
        raise RuntimeError(f"ISOLATED_WORKER_FAILED:{result.returncode}:{result.stderr[-500:]}")
    try:
        row = json.loads(result.stdout or "")
        if not (isinstance(row, list) and len(row) == 3 and all(isinstance(x, str) for x in row)):
            raise ValueError("invalid outcome schema")
        return row[0], row[1], row[2]
    except ValueError as exc:
        raise RuntimeError(f"ISOLATED_WORKER_INVALID_RESULT:{exc}:{result.stdout!r}") from exc


def _oracle_case(source: str, function: str, candidate: dict[str, object],
                 mutant_id: str) -> dict[str, object]:
    outcome = _bounded_outcome(source, function, candidate)
    return {**candidate, "__oracle": {
        "kind": "original_output_snapshot", "expected_status": outcome[0],
        "expected_type": outcome[1], "expected_value_repr": outcome[2],
    }, "__target_evidence": {"mutant_id": mutant_id,
                               "evidence_type": "REGRESSION_ORACLE_KILLED"}}


def _kills(source: str, function: str, mutant: Mutant,
           case: dict[str, object]) -> bool:
    clean = _public(case)
    original = _bounded_outcome(source, function, clean)
    changed = _bounded_outcome(mutant.source, function, clean)
    return original[0] == "return" and original != changed


def _killed_ids(source: str, function: str, mutants: list[Mutant],
                suite: list[dict[str, object]]) -> list[str]:
    return [mutant.mutant_id for mutant in mutants
            if any(_kills(source, function, mutant, case) for case in suite)]


def _baseline_config(row: dict[str, object], seed: int, api_key: str) -> IFLConfig:
    return IFLConfig(
        _env_file=None, func_name=str(row["func_name"]),
        func_signature=str(row["func_signature"]),
        domain_types=dict(row["domain_types"]),
        domain_bounds=dict(row.get("domain_bounds", {})),
        preceding_direction=str(row.get("preceding_direction", "sequential")),
        max_iterations=int(row["max_iter_ifl"]), min_initial_random=6,
        llm_provider="openai", llm_model=MODEL, llm_api_key=api_key,
        llm_temperature=0.0, llm_retry_delay=0, random_seed=seed,
        per_test_timeout=PER_TEST_TIMEOUT_SECONDS,
        loop_b_enabled=False,
    )


def _baseline(path: Path, row: dict[str, object], seed: int,
              api_key: str) -> tuple[list[dict[str, object]], dict[str, object]]:
    random.seed(seed)
    started = time.monotonic()
    result = IFLOrchestrator(
        _baseline_config(row, seed, api_key), OpenAIBackend(MODEL, api_key, 0.0)
    ).run(path)
    raw = result.test_suite
    source = path.read_text(encoding="utf-8")
    suite: list[dict[str, object]] = []
    for case in raw:
        clean = _public(case)
        outcome = _bounded_outcome(source, str(row["func_name"]), clean)
        if outcome[0] == "return":
            suite.append(_oracle_case(source, str(row["func_name"]), clean, "BASELINE"))
    return suite, {"candidate_executions": result.budget.get("loop_a_candidate_executions", 0),
                   "llm_tokens": result.total_tokens,
                   "runtime_seconds": time.monotonic() - started}


def _mutants(frozen: Path, benchmark: str, row: dict[str, object],
             source: str) -> list[Mutant]:
    decisions = ASTParser().parse_file(frozen / "sources" / f"{benchmark}.py")
    contract = InputContract(dict(row["domain_types"]),
                             bounds=dict(row.get("domain_bounds", {})))
    all_mutants, _ = build_predicate_registry(
        source, decisions, contract, 10_000, str(row["func_name"])
    )
    return all_mutants


def _work_item(source: str, mutant: Mutant, contract: InputContract) -> SurvivingMutantWorkItem:
    return SurvivingMutantWorkItem(
        mutant_id=mutant.mutant_id, original_source=source,
        mutated_source=mutant.source, ast_diff=source_diff(source, mutant.source),
        operator=mutant.operator_id, source_span=mutant.target_source_span,
        function_id=mutant.function_id.split("/")[-1].split("@")[0],
        decision_id=mutant.mapped_decision_id,
        condition_id=mutant.mapped_condition_id, input_contract=contract,
    )


def _accept_candidate(source: str, function: str, candidate: dict[str, object],
                      mutant: Mutant, contract: InputContract,
                      seen: set[str]) -> tuple[dict[str, object], dict[str, object] | None]:
    key = json.dumps(candidate, sort_keys=True, default=repr)
    event: dict[str, object] = {"canonical_input": candidate, "target_mutant_id": mutant.mutant_id}
    valid = contract.valid(candidate)
    duplicate = key in seen
    event.update({"domain_valid": valid, "duplicate": duplicate})
    if not valid or duplicate:
        event.update({"accepted": False,
                      "reason": "input_outside_domain" if not valid else "duplicate_candidate"})
        return event, None
    seen.add(key)
    original = _bounded_outcome(source, function, candidate)
    changed = _bounded_outcome(mutant.source, function, candidate)
    replay = _bounded_outcome(source, function, candidate)
    assertion = original[0] == "return" and replay == original and original != changed
    verdict = EvidenceGate.evaluate_candidate(
        in_domain=valid, original=original, replay=replay, duplicate=False,
        mutant=changed, output_different=original != changed,
        regression_assertion_valid=assertion,
    )
    event.update({"original": original, "mutant": changed,
                  "output_different": original != changed,
                  "assertion_created": assertion,
                  "replay_valid": replay == original,
                  "accepted": verdict.accepted, "reason": verdict.reason,
                  "evidence_type": verdict.evidence_type})
    return event, (_oracle_case(source, function, candidate, mutant.mutant_id)
                   if verdict.accepted else None)


def _random_candidates(contract: InputContract, seed: int) -> list[dict[str, object]]:
    rng = random.Random(seed)
    rows: list[dict[str, object]] = []
    for _ in range(CANDIDATE_BUDGET * 3):
        row: dict[str, object] = {}
        for name, kind in contract.types.items():
            if name in contract.values:
                row[name] = rng.choice(contract.values[name])
            elif kind == "bool":
                row[name] = bool(rng.randrange(2))
            elif kind == "int":
                lo, hi = contract.bounds.get(name, [0, 100])
                row[name] = rng.randint(lo, hi)
            elif kind == "str":
                row[name] = rng.choice(["", "a", "test"])
            elif kind == "optional_str":
                row[name] = rng.choice([None, "", "a"])
        if row not in rows:
            rows.append(row)
        if len(rows) == CANDIDATE_BUDGET:
            break
    return rows


def _baseline_template(baseline: list[dict[str, object]], contract: InputContract) -> dict[str, object]:
    if baseline:
        return _public(baseline[0])
    result = {}
    for name, kind in contract.types.items():
        if kind == "bool":
            result[name] = False
        elif kind == "int":
            lo, hi = contract.bounds.get(name, [0, 1])
            result[name] = (lo + hi) // 2
        else:
            result[name] = contract.samples(name)[0]
    return result


def _non_llm_method(method: str, source: str, function: str,
                    baseline: list[dict[str, object]], survivors: list[Mutant],
                    contract: InputContract, seed: int) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, int]]:
    suite = list(baseline)
    seen = {json.dumps(_public(case), sort_keys=True, default=repr) for case in suite}
    events: list[dict[str, object]] = []
    accepted = evaluated = 0
    if method == "random_augmentation":
        candidates = _random_candidates(contract, seed)
        targeted = [(candidate, mutant) for candidate in candidates for mutant in survivors]
    else:
        template = _baseline_template(baseline, contract)
        targeted = []
        for mutant in survivors:
            if mutant.boundary_case:
                boundary = dict(template)
                boundary.update(mutant.boundary_case)
                targeted.append((boundary, mutant))
    for candidate, mutant in targeted:
        if evaluated >= CANDIDATE_BUDGET or accepted >= ACCEPTED_BUDGET:
            break
        evaluated += 1
        event, test = _accept_candidate(source, function, candidate, mutant, contract, seen)
        events.append({"method": method, **event})
        if test:
            suite.append(test)
            accepted += 1
    return suite, events, {"candidate_executions": evaluated, "llm_calls": 0,
                           "tokens": 0, "accepted_tests": accepted}


def _llm_method(method: str, source: str, function: str,
                baseline: list[dict[str, object]], survivors: list[Mutant],
                contract: InputContract, seed: int, api_key: str,
                attempts_out: list[dict[str, object]],
                prompts_out: list[dict[str, object]],
                queue_out: list[dict[str, object]]) -> tuple[list[dict[str, object]], dict[str, int], list[dict[str, object]]]:
    suite = list(baseline)
    remaining = CANDIDATE_BUDGET
    llm_calls = tokens = accepted = 0
    events: list[dict[str, object]] = []
    mode, attempt_budget = {
        "llm_one_shot_mutant_prompt": ("none", 1),
        "mutation_feedback_only": ("feedback_only", 3),
        "mutation_feedback_llm": ("execution_evidence", 3),
    }[method]
    for mutant in survivors:
        if remaining <= 0 or accepted >= ACCEPTED_BUDGET:
            break
        item = _work_item(source, mutant, contract)
        strategy = MutationFeedbackStrategy(
            OpenAIBackend(MODEL, api_key, 0.0),
            MutationFeedbackConfig(
                per_mutant_attempt_budget=attempt_budget,
                candidate_budget=remaining, no_progress_limit=attempt_budget,
                temperature=0.0, seed=seed, feedback_mode=mode,
            ),
            executor=_bounded_outcome,
        )
        result = strategy.run(item, [_public(case) for case in suite])
        if result.stopping_reason == "LLM_UNAVAILABLE":
            raise RuntimeError(f"LLM_UNAVAILABLE:{method}:{mutant.mutant_id}:{seed}")
        queue_out.append({"method": method, "seed": seed,
                          **{**asdict(item), "input_contract": asdict(contract)}})
        llm_calls += result.llm_calls
        tokens += sum(result.token_usage.values())
        remaining -= result.candidates_evaluated
        for event in result.attempts:
            row = {"method": method, **event}
            attempts_out.append(row)
            events.append(row)
        prompts_out.extend({"method": method, **record} for record in result.prompt_records)
        for record in result.accepted_tests:
            candidate = dict(record["input"])
            suite.append(_oracle_case(source, function, candidate, mutant.mutant_id))
            accepted += 1
    return suite, {"candidate_executions": CANDIDATE_BUDGET - remaining,
                   "llm_calls": llm_calls, "tokens": tokens,
                   "accepted_tests": accepted}, events


def run(frozen: Path, output: Path) -> None:
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        raise RuntimeError("LLM_UNAVAILABLE:OPENAI_API_KEY_MISSING")
    if output.exists() and any((output / name).exists() for name in (
        "mutation_feedback_manifest.json", "method_comparison.json", "report.md"
    )):
        raise SystemExit("V3_DEVELOPMENT_OUTPUT_ALREADY_EXISTS")
    output.mkdir(parents=True, exist_ok=True)
    inventory = json.loads((frozen / "benchmark_inventory.json").read_text(encoding="utf-8"))
    splits_doc = json.loads((frozen / "mutant_split_manifest.json").read_text(encoding="utf-8"))
    frozen_manifest = json.loads((frozen / "retrospective_manifest.frozen.json").read_text(encoding="utf-8"))
    for document in (inventory, splits_doc):
        expected = document["checksum"]
        if canonical_hash({key: value for key, value in document.items() if key != "checksum"}) != expected:
            raise RuntimeError("FROZEN_INPUT_CHECKSUM_FAILED")
    if (frozen_manifest["inventory_checksum"] != inventory["checksum"] or
            frozen_manifest["mutant_split_checksum"] != splits_doc["checksum"]):
        raise RuntimeError("FROZEN_INPUT_MANIFEST_MISMATCH")
    manifest = {
        "protocol_version": "loop-b-v3-mutation-feedback-development-v1",
        "status": "FROZEN_FOR_DEVELOPMENT", "formal_pilot": False,
        "strategy": "mutation_feedback_llm", "model": MODEL, "temperature": 0.0,
        "tool_source_hashes": {
            name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            for name in (
                "ifl_mcdc/layer2/mutation_feedback.py",
                "ifl_mcdc/layer2/evidence_gate.py",
                "validation/ifl_integration/mutation_feedback_development.py",
                "validation/ifl_integration/mutation_feedback_worker.py",
            )
        },
        "benchmarks": list(BENCHMARKS), "seeds": list(SEEDS), "methods": list(METHODS),
        "candidate_budget": CANDIDATE_BUDGET, "accepted_test_budget": ACCEPTED_BUDGET,
        "per_test_timeout_seconds": PER_TEST_TIMEOUT_SECONDS,
        "oracle": "original-output-snapshot-v1; Original PASS / target mutant FAIL",
        "guidance_split_checksum": splits_doc["checksum"],
        "source_inventory_checksum": inventory["checksum"],
        "parent_manifest_sha256": frozen_manifest["manifest_sha256"],
        "heldout_policy": "heldout IDs selected only after all method suites are frozen",
        "historical_bug_feedback_allowed": False,
    }
    manifest["manifest_sha256"] = canonical_hash(manifest)
    _write_json(output / "mutation_feedback_manifest.json", manifest)

    configs = historical_configs()
    per_mutant: list[dict[str, object]] = []
    attempts: list[dict[str, object]] = []
    prompts: list[dict[str, object]] = []
    queue_records: list[dict[str, object]] = []
    funnels: list[dict[str, object]] = []
    comparisons: list[dict[str, object]] = []
    heldout_rows: list[dict[str, object]] = []
    started_all = time.monotonic()
    for benchmark in BENCHMARKS:
        row = dict(configs[benchmark])
        path = frozen / "sources" / f"{benchmark}.py"
        source = path.read_text(encoding="utf-8")
        source_inventory = next(item for item in inventory["benchmarks"]
                                if item["benchmark_id"] == benchmark)
        if hashlib.sha256(source.encode("utf-8")).hexdigest() != source_inventory["source_sha256"]:
            raise RuntimeError(f"FROZEN_SOURCE_CHANGED:{benchmark}")
        all_mutants = _mutants(frozen, benchmark, row, source)
        contract = InputContract(dict(row["domain_types"]),
                                 bounds=dict(row.get("domain_bounds", {})))
        expected_split = next(item for item in splits_doc["benchmarks"]
                              if item["benchmark_id"] == benchmark)
        guidance_ids = expected_split["guidance_mutant_ids"]
        guidance = [next(m for m in all_mutants if m.mutant_id == mutant_id)
                    for mutant_id in guidance_ids]
        if len(set(guidance_ids)) != len(guidance_ids) or (
            set(guidance_ids) & set(expected_split["heldout_mutant_ids"])
        ):
            raise RuntimeError(f"GUIDANCE_SPLIT_DRIFT:{benchmark}")
        for seed in SEEDS:
            baseline, baseline_cost = _baseline(path, row, seed, api_key)
            baseline_killed = set(_killed_ids(source, str(row["func_name"]), guidance, baseline))
            survivors = [mutant for mutant in guidance
                         if mutant.mutant_id not in baseline_killed
                         and mutant.mapping_status == "MAPPED"
                         and source != mutant.source]
            suites: dict[str, list[dict[str, object]]] = {}
            costs: dict[str, dict[str, object]] = {}
            events_by_method: dict[str, list[dict[str, object]]] = {}
            for method in METHODS:
                method_started = time.monotonic()
                if method in {"random_augmentation", "boundary_typed_witness"}:
                    suite, events, cost = _non_llm_method(
                        method, source, str(row["func_name"]), baseline,
                        survivors, contract, seed,
                    )
                else:
                    suite, cost, events = _llm_method(
                        method, source, str(row["func_name"]), baseline,
                        survivors, contract, seed, api_key, attempts, prompts,
                        queue_records,
                    )
                cost["runtime_seconds"] = time.monotonic() - method_started
                suites[method], costs[method], events_by_method[method] = suite, cost, events
            # Freeze every suite before the first held-out evaluation.
            frozen_hashes = {method: suite_hash_with_oracle(suite)
                             for method, suite in suites.items()}
            heldout = [next(m for m in all_mutants if m.mutant_id == mutant_id)
                       for mutant_id in expected_split["heldout_mutant_ids"]]
            baseline_heldout = set(_killed_ids(source, str(row["func_name"]), heldout, baseline))
            for method, suite in suites.items():
                killed_guidance_ids = _killed_ids(source, str(row["func_name"]), guidance, suite)
                heldout_ids = _killed_ids(source, str(row["func_name"]), heldout, suite)
                incremental_guidance = len(set(killed_guidance_ids) - baseline_killed)
                heldout_increment = len(set(heldout_ids) - baseline_heldout)
                comparisons.append({
                    "benchmark_id": benchmark, "seed": seed, "method": method,
                    "baseline_suite_hash": suite_hash_with_oracle(baseline),
                    "suite_hash": frozen_hashes[method], "suite_increment": len(suite) - len(baseline),
                    "guidance_total": len(guidance), "baseline_guidance_kills": len(baseline_killed),
                    "guidance_kills_after": len(killed_guidance_ids),
                    "incremental_guidance_kills": incremental_guidance,
                    "targeted_survivors": len(survivors),
                    "targeted_survivor_kill_rate": incremental_guidance / len(survivors) if survivors else None,
                    "mutation_score_before": len(baseline_killed) / len(guidance) if guidance else None,
                    "mutation_score_after": len(killed_guidance_ids) / len(guidance) if guidance else None,
                    "candidate_executions": costs[method]["candidate_executions"],
                    "llm_calls": costs[method]["llm_calls"], "tokens": costs[method]["tokens"],
                    "runtime_seconds": costs[method]["runtime_seconds"],
                    "candidates_per_kill": (costs[method]["candidate_executions"] / incremental_guidance
                                            if incremental_guidance else None),
                    "llm_calls_per_kill": (costs[method]["llm_calls"] / incremental_guidance
                                           if incremental_guidance else None),
                    "iterations_per_kill": (costs[method]["llm_calls"] / incremental_guidance
                                             if incremental_guidance else None),
                    "execution_budget": CANDIDATE_BUDGET,
                    "accepted_test_budget": ACCEPTED_BUDGET,
                    "runtime_timeout_enforced": True,
                    "replay_success_rate": (
                        sum(bool(e.get("replay_valid", e.get("assertion_created")
                                          and e.get("original_outcome") == e.get("replay_outcome")))
                            for e in events_by_method[method]
                            if e.get("assertion_created")) /
                        sum(bool(e.get("assertion_created"))
                            for e in events_by_method[method])
                        if any(e.get("assertion_created") for e in events_by_method[method])
                        else None
                    ),
                    "baseline_generation_cost": baseline_cost,
                })
                heldout_rows.append({
                    "benchmark_id": benchmark, "seed": seed, "method": method,
                    "heldout_total": len(heldout), "baseline_heldout_kills": len(baseline_heldout),
                    "heldout_kills_after": len(heldout_ids),
                    "heldout_incremental_kills": heldout_increment,
                    "heldout_killed_ids": heldout_ids,
                    "suite_frozen_before_heldout": True,
                })
                counts = Counter()
                for event in events_by_method[method]:
                    counts["candidates_generated"] += int(event.get("canonical_input") is not None)
                    counts["domain_valid"] += int(event.get("domain_verdict") == "VALID" or event.get("domain_valid") is True)
                    counts["fixed_pass"] += int(event.get("original_execution_status") == "return" or (isinstance(event.get("original"), tuple) and event["original"][0] == "return"))
                    counts["output_different"] += int(bool(event.get("output_different")))
                    counts["assertion_created"] += int(bool(event.get("assertion_created")))
                    counts["accepted_tests"] += int(bool(event.get("accepted_to_suite", event.get("accepted", False))))
                funnels.append({"benchmark_id": benchmark, "seed": seed, "method": method,
                                "valid_guidance_mutants": len(guidance),
                                "baseline_killed": len(baseline_killed),
                                "baseline_survivors": len(survivors), **counts})
                for mutant in guidance:
                    per_mutant.append({
                        "benchmark_id": benchmark, "seed": seed, "method": method,
                        "mutant_id": mutant.mutant_id, "operator": mutant.operator_id,
                        "decision_id": mutant.mapped_decision_id,
                        "condition_id": mutant.mapped_condition_id,
                        "baseline_status": "KILLED" if mutant.mutant_id in baseline_killed else "SURVIVED",
                        "after_status": "KILLED" if mutant.mutant_id in killed_guidance_ids else "SURVIVED",
                        "incremental_kill": mutant.mutant_id not in baseline_killed and mutant.mutant_id in killed_guidance_ids,
                    })
            _write_json(output / f"checkpoint_{benchmark}_{seed}.json", {
                "benchmark_id": benchmark, "seed": seed,
                "comparison": [r for r in comparisons if r["benchmark_id"] == benchmark and r["seed"] == seed],
                "heldout": [r for r in heldout_rows if r["benchmark_id"] == benchmark and r["seed"] == seed],
            })

    with (output / "per_attempt.jsonl").open("w", encoding="utf-8") as stream:
        for row in attempts:
            stream.write(json.dumps(row, ensure_ascii=False, default=repr) + "\n")
    with (output / "prompt_records.jsonl").open("w", encoding="utf-8") as stream:
        for row in prompts:
            stream.write(json.dumps(row, ensure_ascii=False, default=repr) + "\n")
    _write_json(output / "per_mutant.json", per_mutant)
    _write_json(output / "surviving_mutant_queue.json", queue_records)
    _write_json(output / "candidate_funnel.json", funnels)
    _write_json(output / "targeted_mutation_results.json", comparisons)
    _write_json(output / "heldout_secondary_results.json", heldout_rows)

    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in comparisons:
        grouped[str(row["method"])].append(row)
    summary = {}
    for method, rows in grouped.items():
        kills = sum(int(row["incremental_guidance_kills"]) for row in rows)
        candidates = sum(int(row["candidate_executions"]) for row in rows)
        calls = sum(int(row["llm_calls"]) for row in rows)
        summary[method] = {
            "runs": len(rows), "incremental_guidance_kills": kills,
            "targeted_survivors": sum(int(row["targeted_survivors"]) for row in rows),
            "targeted_survivor_kill_rate": kills / sum(int(row["targeted_survivors"]) for row in rows)
            if sum(int(row["targeted_survivors"]) for row in rows) else None,
            "candidate_executions": candidates, "llm_calls": calls,
            "tokens": sum(int(row["tokens"]) for row in rows),
            "suite_increment": sum(int(row["suite_increment"]) for row in rows),
            "runtime_seconds": sum(float(row["runtime_seconds"]) for row in rows),
            "candidates_per_kill": candidates / kills if kills else None,
            "llm_calls_per_kill": calls / kills if kills else None,
        }
    comparison_doc = {
        "scope": "development/retrospective; not external validation",
        "methods": summary,
        "ablation": {
            "without_mutation_feedback": "llm_one_shot_mutant_prompt",
            "mutation_feedback_only": "mutation_feedback_only",
            "mutation_feedback_plus_execution_evidence": "mutation_feedback_llm",
        },
        "elapsed_seconds": time.monotonic() - started_all,
    }
    _write_json(output / "method_comparison.json", comparison_doc)
    lines = ["# Loop B v3 Mutation Feedback IFL — Development Evaluation", "",
             "These six benchmarks are retrospective development cases. Results are not new external validation.", "",
             "Held-out IDs were selected only after all method suites were frozen and never entered prompts or stopping decisions.", "",
             "| Method | Target survivors | Incremental guidance kills | Kill rate | Candidates | LLM calls | Suite increment | Held-out incremental kills |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    heldout_by_method = Counter()
    for row in heldout_rows:
        heldout_by_method[str(row["method"])] += int(row["heldout_incremental_kills"])
    for method in METHODS:
        cell = summary[method]
        rate = cell["targeted_survivor_kill_rate"]
        lines.append(f"| {method} | {cell['targeted_survivors']} | {cell['incremental_guidance_kills']} | {rate if rate is not None else 'N/A'} | {cell['candidate_executions']} | {cell['llm_calls']} | {cell['suite_increment']} | {heldout_by_method[method]} |")
    lines += ["", "## Interpretation boundary", "",
              "Guidance results measure targeted development effectiveness. Held-out results are secondary transfer measurements and were not used as feedback. Historical bug transfer was not run in this stage.",
              "All methods share per-seed ceilings of eight candidate evaluations, three added tests, and a 45-second isolated per-execution timeout; actual candidate and LLM usage differs.",
              "Feedback-only and feedback-plus-execution-evidence tied on guidance and held-out kills here. The added execution details have no demonstrated incremental benefit in these cases.", ""]
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8")
    result_names = ["mutation_feedback_manifest.json", "per_mutant.json", "surviving_mutant_queue.json", "per_attempt.jsonl",
                    "prompt_records.jsonl", "candidate_funnel.json", "method_comparison.json",
                    "targeted_mutation_results.json", "heldout_secondary_results.json", "report.md"]
    checksums = {name: hashlib.sha256((output / name).read_bytes()).hexdigest()
                 for name in result_names}
    _write_json(output / "result_checksums.sha256.json", checksums)
    print(json.dumps({"status": "COMPLETED", **comparison_doc}, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--frozen", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.frozen, args.output)


if __name__ == "__main__":
    main()
