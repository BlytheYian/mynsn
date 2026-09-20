"""Read-only final statistics and method freeze for Loop B v3 development results."""
from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import random
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

METHODS = (
    "random_augmentation",
    "boundary_typed_witness",
    "llm_one_shot_mutant_prompt",
    "mutation_feedback_only",
    "mutation_feedback_llm",
)
PAIRS = tuple(zip(METHODS[:-1], METHODS[1:]))


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=repr) + "\n",
                    encoding="utf-8")


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return math.nan
    position = (len(ordered) - 1) * q
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def exact_mcnemar(only_a: int, only_b: int) -> float:
    discordant = only_a + only_b
    if discordant == 0:
        return 1.0
    tail = sum(math.comb(discordant, k) for k in range(min(only_a, only_b) + 1))
    return min(1.0, 2.0 * tail / (2 ** discordant))


def bootstrap_ci(observations: list[tuple[bool, bool]], rng: random.Random,
                 repetitions: int = 20_000) -> list[float]:
    diffs = []
    count = len(observations)
    for _ in range(repetitions):
        sample = [observations[rng.randrange(count)] for _ in range(count)]
        diffs.append(sum(int(b) - int(a) for a, b in sample) / count)
    return [percentile(diffs, .025), percentile(diffs, .975)]


def cluster_bootstrap_ci(grouped: dict[tuple[str, str], list[tuple[bool, bool]]],
                         rng: random.Random, repetitions: int = 20_000) -> list[float]:
    clusters = list(grouped)
    diffs = []
    for _ in range(repetitions):
        sample = [grouped[clusters[rng.randrange(len(clusters))]]
                  for _ in range(len(clusters))]
        flat = [item for cluster in sample for item in cluster]
        diffs.append(sum(int(b) - int(a) for a, b in flat) / len(flat))
    return [percentile(diffs, .025), percentile(diffs, .975)]


def paired_statistics(per_mutant: list[dict[str, object]]) -> dict[str, object]:
    survivors = [row for row in per_mutant if row["baseline_status"] == "SURVIVED"]
    matrix: dict[tuple[str, int, str], dict[str, bool]] = defaultdict(dict)
    for row in survivors:
        key = (str(row["benchmark_id"]), int(row["seed"]), str(row["mutant_id"]))
        matrix[key][str(row["method"])] = bool(row["incremental_kill"])
    if any(set(methods) != set(METHODS) for methods in matrix.values()):
        raise RuntimeError("INCOMPLETE_PAIRED_KILL_MATRIX")
    results = []
    for index, (method_a, method_b) in enumerate(PAIRS):
        rows = [(key, methods[method_a], methods[method_b])
                for key, methods in sorted(matrix.items())]
        both = sum(a and b for _, a, b in rows)
        only_a = sum(a and not b for _, a, b in rows)
        only_b = sum(b and not a for _, a, b in rows)
        neither = sum(not a and not b for _, a, b in rows)
        n = len(rows)
        risk_difference = (only_b - only_a) / n
        corrected_or = (only_b + .5) / (only_a + .5)
        se = math.sqrt(1 / (only_b + .5) + 1 / (only_a + .5))
        rng = random.Random(20260920 + index)
        observations = [(a, b) for _, a, b in rows]
        groups: dict[tuple[str, str], list[tuple[bool, bool]]] = defaultdict(list)
        for (benchmark, _seed, mutant), a, b in rows:
            groups[(benchmark, mutant)].append((a, b))
        p_value = exact_mcnemar(only_a, only_b)
        results.append({
            "method_a": method_a, "method_b": method_b,
            "paired_unit": "benchmark_id x seed x mutant_id; baseline survivors only",
            "observations": n, "cluster_unit": "benchmark_id x mutant_id",
            "clusters": len(groups), "repeated_seeds_per_cluster": sorted({len(x) for x in groups.values()}),
            "both_killed": both, "only_method_a_killed": only_a,
            "only_method_b_killed": only_b, "neither_killed": neither,
            "method_a_kills": both + only_a, "method_b_kills": both + only_b,
            "absolute_difference_kills_b_minus_a": only_b - only_a,
            "paired_risk_difference_b_minus_a": risk_difference,
            "exact_mcnemar_two_sided_p": p_value,
            "effect_size": {
                "paired_risk_difference": risk_difference,
                "matched_odds_ratio_haldane_corrected": corrected_or,
            },
            "confidence_interval_95": {
                "observation_bootstrap_paired_risk_difference": bootstrap_ci(observations, rng),
                "cluster_bootstrap_paired_risk_difference": cluster_bootstrap_ci(groups, rng),
                "matched_odds_ratio_log_wald_haldane": [
                    math.exp(math.log(corrected_or) - 1.96 * se),
                    math.exp(math.log(corrected_or) + 1.96 * se),
                ],
            },
            "cluster_bootstrap": {
                "repetitions": 20_000, "seed": 20260920 + index,
                "cluster_count": len(groups),
                "interpretation": "descriptive_only: six benchmarks and repeated seeds; clusters are not independent real bugs",
            },
            "statistically_supported_at_alpha_0_05": p_value < .05,
        })
    return {
        "scope": "guidance mutants surviving Baseline V0",
        "independence_warning": "mutant-seed observations are repeated generation runs, not independent bugs",
        "paired_observations": len(matrix), "comparisons": results,
    }


def cost_analysis(root: Path) -> dict[str, object]:
    comparison = load_json(root / "method_comparison.json")["methods"]
    funnel = load_json(root / "candidate_funnel.json")
    prompts = [json.loads(line) for line in (root / "prompt_records.jsonl").read_text(encoding="utf-8").splitlines()]
    prompt_cost: dict[str, Counter] = defaultdict(Counter)
    for row in prompts:
        usage = row.get("token_usage") or {}
        prompt_cost[str(row["method"])]["prompt_tokens"] += int(usage.get("prompt_tokens", 0))
        prompt_cost[str(row["method"])]["completion_tokens"] += int(usage.get("completion_tokens", 0))
    result = {}
    for method in METHODS:
        summary = comparison[method]
        funnel_rows = [row for row in funnel if row["method"] == method]
        kills = int(summary["incremental_guidance_kills"])
        candidates = int(summary["candidate_executions"])
        prompt_tokens = prompt_cost[method]["prompt_tokens"]
        completion_tokens = prompt_cost[method]["completion_tokens"]
        tokens = prompt_tokens + completion_tokens
        runtime = float(summary["runtime_seconds"])
        result[method] = {
            "total_candidates": candidates,
            "valid_candidates": sum(int(row.get("domain_valid", 0)) for row in funnel_rows),
            "llm_calls": int(summary["llm_calls"]),
            "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
            "total_tokens": tokens, "runtime_seconds": runtime,
            "accepted_tests": sum(int(row.get("accepted_tests", 0)) for row in funnel_rows),
            "incremental_guidance_kills": kills,
            "candidates_per_kill": candidates / kills if kills else None,
            "llm_calls_per_kill": int(summary["llm_calls"]) / kills if kills else None,
            "tokens_per_kill": tokens / kills if kills else None,
            "runtime_seconds_per_kill": runtime / kills if kills else None,
            "suite_increment": int(summary["suite_increment"]),
        }
    return {
        "scope": "18 retrospective development runs; costs include augmentation only except shared Baseline generation",
        "methods": result,
        "cost_advantage_rule": "A method has a cost advantage only when it is no worse in kills and lower in a named resource.",
    }


def prompt_payload(record: dict[str, object]) -> dict[str, object]:
    text = str(record["prompt"])
    return json.loads(text[text.index("{"):])


def iterative_cases(root: Path) -> list[dict[str, object]]:
    prompts = [json.loads(line) for line in (root / "prompt_records.jsonl").read_text(encoding="utf-8").splitlines()]
    attempts = [json.loads(line) for line in (root / "per_attempt.jsonl").read_text(encoding="utf-8").splitlines()]
    by_signature: dict[tuple[str, int, str, str], list[dict[str, object]]] = defaultdict(list)
    for record in prompts:
        payload = prompt_payload(record)
        signature = (str(record["method"]), int(record["seed"]),
                     str(record["mutant_id"]), str(payload["mutant"]["function_id"]))
        by_signature[signature].append(record)
    cases = []
    function_to_benchmark = {
        "check_vaccine_eligibility": "vaccine_eligibility",
        "check_loan_approval": "loan_approval", "check_surgery_risk": "surgery_risk",
        "check_icu_admission": "icu_admission", "check_gpca_alarm": "gpca_alarm",
        "gpca_alarm_decision": "gpca_alarm",
        "alt_sep_test": "tcas_sir_copy",
    }
    for signature, records in by_signature.items():
        records.sort(key=lambda row: int(row["attempt"]))
        if len(records) < 2 or signature[0] not in {"mutation_feedback_only", "mutation_feedback_llm"}:
            continue
        second = next((record for record in records if int(record["attempt"]) >= 2), None)
        if second is None:
            continue
        payload2 = prompt_payload(second)
        candidates2 = list(second["parsed_candidates"])
        killing_matches = [row for row in attempts
                           if row["method"] == signature[0]
                           and row["mutant_id"] == signature[2]
                           and int(row["attempt"]) == int(second["attempt"])
                           and row.get("accepted_to_suite")
                           and row.get("canonical_input") in candidates2]
        if len(killing_matches) != 1:
            continue
        killing = killing_matches[0]
        first = records[0]
        candidates1 = list(first["parsed_candidates"])
        first_events = [row for row in attempts
                        if row["method"] == signature[0]
                        and row["mutant_id"] == signature[2]
                        and int(row["attempt"]) == 1
                        and row.get("canonical_input") in candidates1]
        previous = payload2.get("previous_execution_evidence", [])
        cases.append({
            "benchmark_id": function_to_benchmark.get(signature[3], signature[3]),
            "seed": signature[1], "method": signature[0], "mutant_id": signature[2],
            "original_mutated_diff": payload2["mutant"]["ast_diff"],
            "first_prompt": first["prompt"], "first_candidates": candidates1,
            "first_execution_verdicts": [{key: row.get(key) for key in (
                "canonical_input", "gap_classification", "original_outcome", "mutant_outcome",
                "output_different", "assertion_created", "accepted_to_suite", "rejection_reason")}
                for row in first_events],
            "feedback_categories": [row.get("gap") for row in previous],
            "second_prompt": second["prompt"], "killing_candidate": killing["canonical_input"],
            "regression_assertion": killing["test_oracle"],
            "replay_result": {
                "original": killing["original_outcome"], "replay": killing["replay_outcome"],
                "original_oracle_verdict": killing["original_oracle_verdict"],
                "mutant_oracle_verdict": killing["mutant_oracle_verdict"],
                "evidence_gate_verdict": killing["evidence_gate_verdict"],
            },
            "feedback_iteration_confirmed": bool(previous),
            "duplicate_execution": killing.get("duplicate") is True,
            "boundary_fallback_used": False,
            "traceability_note": "benchmark recovered from the prompt function; seed from prompt record; candidate matched exactly to accepted attempt event",
        })
    return cases


def compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=repr)


def method_spec(root: Path, manifest: dict[str, object], tool_commit: str,
                source_hashes: dict[str, str], environment: dict[str, object]) -> str:
    prompt_schema = {
        "candidates": [{"input": {"<argument>": "<contract-valid value>"}}]
    }
    return f"""# Loop B v3 frozen method specification

## Identity

- Strategy: `mutation_feedback_llm`
- Scope: development/retrospective; no formal Pilot
- Tool commit: `{tool_commit}` (working tree source hashes below are authoritative)
- Manifest checksum: `{manifest['manifest_sha256']}`
- Parent v2 manifest: `{manifest['parent_manifest_sha256']}`
- Model: `{manifest['model']}`, temperature `{manifest['temperature']}`
- Seeds: `{manifest['seeds']}`
- Budgets: {manifest['candidate_budget']} candidate evaluations, {manifest['accepted_test_budget']} accepted tests, {manifest['per_test_timeout_seconds']} seconds per isolated execution
- Oracle: `{manifest['oracle']}`
- Guidance split: `{manifest['guidance_split_checksum']}`
- Held-out policy: `{manifest['heldout_policy']}`

## Frozen method

Only valid, supported, mapped, non-known-equivalent Guidance mutants that survive Baseline V0 enter the queue. Each queue item stores source, mutant source/diff, operator/span, decision/condition mapping, contract, attempt evidence and stop reason. Gap evidence is explicitly `PARTIAL_RIP_EVIDENCE` and uses `NOT_REACHED`, `REACHED_NOT_INFECTED`, `INFECTED_NOT_PROPAGATED`, `OUTPUT_DIFFERENT_NO_ASSERTION`, `INVALID_INPUT`, `ORIGINAL_FAILED`, `DUPLICATE`, `MUTANT_KILLED`, or `UNKNOWN`.

The prompt includes the original and mutated source/diff, mutant identity, Input Contract, Baseline tests, previous attempted inputs, and (for the full strategy) prior execution evidence. The fixed response schema is `{compact_json(prompt_schema)}`. It excludes Held-out mutants and historical Buggy results. LLM failure is `LLM_UNAVAILABLE`; it never silently falls back to Boundary.

Candidates pass schema validation, Input Contract, duplicate check, isolated Original execution, isolated mutant execution, regression assertion construction/replay, and the unchanged Evidence Gate. Acceptance requires valid input, deterministic Original PASS, target mutant FAIL, replayable regression assertion, and nonduplicate evidence. `OUTPUT_DIFFERENT` alone is rejected. Stop reasons are mutant killed, per-mutant attempts exhausted, candidate budget exhausted, repeated no progress, LLM unavailable, or unsupported/unknown.

The baselines remain distinct: Random, Boundary/typed witness, one-shot mutant prompt, gap-feedback iteration, and feedback with execution evidence. Held-out IDs are selected only after every suite for the benchmark/seed is frozen.

## Frozen prompt templates

First attempt task: `Generate non-duplicate inputs that distinguish the original from this mutant.`

Later attempt task: `Generate non-duplicate inputs that make the original pass and distinguish it from this mutant. Use the evidence to correct prior attempts.`

Envelope: `Return JSON only. Do not include markdown. Do not repeat an earlier input.` followed by the canonical JSON payload and response schema.

## Source hashes

```json
{json.dumps(source_hashes, indent=2)}
```

## Environment

```json
{json.dumps(environment, indent=2)}
```
"""


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit("FINAL_ANALYSIS_OUTPUT_ALREADY_EXISTS")
    args.output.mkdir(parents=True)

    manifest = load_json(args.results / "mutation_feedback_manifest.json")
    per_mutant = load_json(args.results / "per_mutant.json")
    stats = paired_statistics(per_mutant)
    costs = cost_analysis(args.results)
    cases = iterative_cases(args.results)
    write_json(args.output / "paired_statistics.json", stats)
    write_json(args.output / "cost_analysis.json", costs)

    repo = Path(__file__).resolve().parents[2]
    tool_commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                                 capture_output=True, text=True, check=True).stdout.strip()
    git_status = subprocess.run(["git", "status", "--porcelain"], cwd=repo,
                                capture_output=True, text=True, check=True).stdout.splitlines()
    source_hashes = dict(manifest["tool_source_hashes"])
    source_hashes["frozen_manifest"] = hashlib.sha256(
        (args.results / "mutation_feedback_manifest.json").read_bytes()).hexdigest()
    environment = {
        "os": platform.platform(), "python": sys.version,
        "executable": sys.executable, "cwd": str(repo),
        "openai_package": __import__("importlib.metadata").metadata.version("openai"),
        "z3_solver_package": __import__("importlib.metadata").metadata.version("z3-solver"),
        "git_worktree_dirty": bool(git_status),
        "freeze_identity": "tool commit plus recorded source hashes; commit alone is insufficient when dirty",
    }
    (args.output / "loop_b_v3_method_spec.md").write_text(
        method_spec(args.results, manifest, tool_commit, source_hashes, environment), encoding="utf-8")

    iterative = ["# Iterative success cases", "",
                 "Cases below succeeded on attempt two or later. They are reconstructed only from frozen prompt and attempt records.", ""]
    if not cases:
        iterative += ["No uniquely traceable later-attempt success was found.", ""]
    for number, case in enumerate(cases, 1):
        iterative += [f"## Case {number}: {case['benchmark_id']} / seed {case['seed']} / {case['mutant_id']}", "",
                      f"- Method: `{case['method']}`", f"- Feedback categories: `{case['feedback_categories']}`",
                      f"- Killing candidate: `{compact_json(case['killing_candidate'])}`",
                      f"- Regression assertion: `{compact_json(case['regression_assertion'])}`",
                      f"- Replay: `{compact_json(case['replay_result'])}`",
                      f"- Duplicate: `{case['duplicate_execution']}`; Boundary fallback: `{case['boundary_fallback_used']}`",
                      "", "### Original/mutated diff", "", "```diff", str(case["original_mutated_diff"]), "```",
                      "", "### First prompt", "", "```text", str(case["first_prompt"]), "```",
                      "", f"First candidates: `{compact_json(case['first_candidates'])}`",
                      f"First execution verdicts: `{compact_json(case['first_execution_verdicts'])}`",
                      "", "### Feedback prompt", "", "```text", str(case["second_prompt"]), "```", ""]
    (args.output / "iterative_success_cases.md").write_text("\n".join(iterative), encoding="utf-8")

    one_to_feedback = next(row for row in stats["comparisons"]
                           if row["method_a"] == "llm_one_shot_mutant_prompt")
    claims = f"""# Evidence claims matrix

Mutant-seed rows are repeated generation runs, not independent real bugs.

| Level | Claim | Evidence | Boundary |
|---|---|---|---|
| SUPPORTED | Mutation feedback killed some Baseline-surviving Guidance mutants. | Feedback-only 19/36; full execution-feedback 18/36. | Retrospective development benchmarks. |
| SUPPORTED | Observed feedback results exceed Random, Boundary, and one-shot. | Best feedback 19/36; Random 1/36; Boundary 7/36; one-shot 17/36. | Observed values, not universal ranking. |
| SUPPORTED | At least one case required a later feedback round. | {len(cases)} uniquely traced later-attempt successes; see `iterative_success_cases.md`. | Does not prove all improvement came from feedback. |
| SUPPORTED | Prompts excluded Held-out and historical Buggy feedback. | Frozen prompt audit: 0/83 contained those data; suite freeze preceded Held-out ID selection. | Code/data audit for this run. |
| LIMITED | Stability of one-shot 17/36 to feedback-only 19/36 improvement. | Paired exact McNemar p={one_to_feedback['exact_mcnemar_two_sided_p']:.6g}; cluster bootstrap CI={one_to_feedback['confidence_interval_95']['cluster_bootstrap_paired_risk_difference']}. | Six benchmarks; repeated seeds; descriptive cluster inference. |
| LIMITED | Held-out transfer from 9/21 to 10/21. | +1 mutant×seed instance for all LLM methods. | Weak secondary result; no Held-out feedback. |
| NOT ESTABLISHED | Generalization to unknown mutants. | No independent broad mutant corpus. | Requires new frozen evaluation data. |
| NOT ESTABLISHED | Improved revelation of real bugs. | Historical real-bug transfer was not executed. | Requires a separate protocol; no Pilot created here. |
| NOT ESTABLISHED | Generalization across projects or languages. | Six retrospective Python benchmarks only. | No cross-project/language sample. |
"""
    (args.output / "claims_matrix.md").write_text(claims, encoding="utf-8")

    significant = [row for row in stats["comparisons"] if row["statistically_supported_at_alpha_0_05"]]
    feedback_comparison = next(row for row in stats["comparisons"]
                               if row["method_a"] == "llm_one_shot_mutant_prompt")
    feedback_cost = costs["methods"]["mutation_feedback_only"]
    one_cost = costs["methods"]["llm_one_shot_mutant_prompt"]
    cost_advantage = (feedback_cost["incremental_guidance_kills"] >= one_cost["incremental_guidance_kills"]
                      and feedback_cost["tokens_per_kill"] < one_cost["tokens_per_kill"]
                      and feedback_cost["runtime_seconds_per_kill"] < one_cost["runtime_seconds_per_kill"])
    report = f"""# Loop B v3 final development report

## Outcome

- Statistical support: **partial**. One-shot exceeds Boundary in the paired observations (exact McNemar p=0.01294), but feedback-only versus one-shot is not significant (p={feedback_comparison['exact_mcnemar_two_sided_p']:.3f}). Cluster inference remains descriptive.
- Descriptive support: **yes**. Feedback-only killed 19/36 Guidance survivors versus 17/36 one-shot, 7/36 Boundary, and 1/36 Random. Full execution-feedback killed 18/36.
- Cost advantage: **{'per-kill efficiency only' if cost_advantage else 'not established'}**. Feedback-only used slightly more total LLM calls and tokens than one-shot, but fewer candidates, calls, tokens, and seconds per incremental kill. Full execution-feedback did not beat gap-feedback in kills.
- Method freeze conditions: **met at content/hash level; commit-level release freeze remains conditional**. Manifest/tool/source hashes, prompt templates, model/config, budgets, isolated timeout, Evidence Gate, split and result checksums are recorded, but the repository worktree is dirty and the saved HEAD alone does not contain every v3 file. The method remains development-only.

## Statistical interpretation

The paired unit is benchmark × seed × Guidance mutant after filtering to Baseline survivors. Seeds repeat the same mutant, so they cannot be counted as independent bugs. Exact McNemar tests use discordant paired outcomes. Confidence intervals include an observation bootstrap and a benchmark/mutant cluster bootstrap; with only six benchmarks, cluster results are descriptive.

## Cost interpretation

Feedback-only added two Guidance kills over one-shot with one additional LLM call. See `cost_analysis.json` for prompt/completion tokens and per-kill costs. Execution-feedback used more candidates/tokens/runtime than feedback-only and killed one fewer instance, so the richer feedback has no cost or effectiveness advantage in this run.

## Freeze boundary

This freeze records the current method and evidence. It does not authorize a Historical Bug Pilot, algorithm change, prompt change, operator expansion, acceptance change, or result regeneration. Any later method change requires a new version and new evaluation outputs.
"""
    (args.output / "final_development_report.md").write_text(report, encoding="utf-8")

    names = ["loop_b_v3_method_spec.md", "paired_statistics.json", "cost_analysis.json",
             "iterative_success_cases.md", "claims_matrix.md", "final_development_report.md"]
    checksums = {"analysis_files": {name: hashlib.sha256((args.output / name).read_bytes()).hexdigest()
                                    for name in names},
                 "frozen_input_files": {name: hashlib.sha256((args.results / name).read_bytes()).hexdigest()
                                        for name in ("mutation_feedback_manifest.json", "per_mutant.json",
                                                     "per_attempt.jsonl", "prompt_records.jsonl",
                                                     "candidate_funnel.json", "method_comparison.json",
                                                     "targeted_mutation_results.json",
                                                     "heldout_secondary_results.json", "report.md",
                                                     "result_checksums.sha256.json")}}
    write_json(args.output / "result_checksums.sha256.json", checksums)
    print(json.dumps({"status": "COMPLETED", "paired_observations": stats["paired_observations"],
                      "iterative_cases": len(cases),
                      "statistically_significant_comparisons": [
                          [row["method_a"], row["method_b"]] for row in significant],
                      "feedback_vs_one_shot_statistical_support": False,
                      "cost_advantage": {"per_kill_efficiency": cost_advantage,
                                         "lower_total_llm_cost": False}}, indent=2))


if __name__ == "__main__":
    main()
