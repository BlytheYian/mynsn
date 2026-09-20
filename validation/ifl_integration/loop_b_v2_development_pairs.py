"""Run the three disclosed pairs as development-only Loop B v2 validation."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from .loop_b_v2_development import select_seeds
from .real_bug_pilot_adapters import ContainerAdapter
from .real_bug_pilot_registry import PAIRS as PAIR_REGISTRY
from .real_bug_pilot_runner import (
    GenerationPhaseContext,
    MethodNoValidBaseline,
    freeze_suite,
    generate,
)


PAIRS = ("black-17", "youtube-dl-7", "httpie-3")
FAMILIES = {
    "numeric_boundary_witness": "NUMERIC_COMPARISON",
    "optional_identity_witness": "OPTIONAL_IDENTITY",
    "string_prefix_witness": "STRING_PREFIX",
}


def _events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _summarize(pair_id: str, rows: list[dict], events: list[dict]) -> dict:
    enhanced_meta = [row["generation"]["enhanced"].get("development_loop_b", {}) for row in rows]
    registries = [item for meta in enhanced_meta for item in meta.get("registry", [])]
    registry = enhanced_meta[0].get("registry", []) if enhanced_meta else []
    inventory = [item for meta in enhanced_meta for item in meta.get("predicate_inventory", [])]
    guidance = [item for meta in enhanced_meta for item in meta.get("guidance", [])]
    pair_events = [event for event in events if event.get("pair_id") == pair_id]
    evaluated = [event for event in pair_events if event.get("event") == "candidate_evaluated"]
    generated = [event for event in pair_events if event.get("event") == "candidate_generated"]
    supported = [item for item in registries
                 if item.get("split") == "guidance" and item.get("mapping_status") == "MAPPED"]
    killed = sum(item.get("baseline_killed") is True for item in guidance)
    survived = sum(item.get("baseline_killed") is False for item in guidance)
    supported_survivors = sum(
        item.get("baseline_killed") is False and item.get("mapping_status") == "MAPPED"
        for item in guidance
    )
    baseline_hashes = [row.get("baseline_suite_id") for row in rows if row.get("baseline_suite_id")]
    enhanced_hashes = [row.get("enhanced_suite_id") for row in rows if row.get("enhanced_suite_id")]
    changed = sum(a != b for a, b in zip(baseline_hashes, enhanced_hashes))
    gate_accepted = sum(event.get("accepted_to_suite") is True for event in evaluated)
    unsupported = [item for item in inventory if item.get("status") != "SUPPORTED"]
    budget_exhausted = any(
        "BUDGET" in str(event.get("rejection_reason", "")) for event in evaluated
    )
    if gate_accepted and changed:
        status = "COMPENSATED"
    elif budget_exhausted:
        status = "BUDGET_EXHAUSTED"
    elif not supported and unsupported:
        status = "INPUT_CONTRACT_UNSUPPORTED"
    elif supported_survivors == 0 and killed:
        status = "NO_COMPENSATION_NEEDED"
    else:
        status = "NO_SUPPORTED_SURVIVOR"
    mappings = [{key: item.get(key) for key in (
        "mutant_id", "operator_id", "mapping_status", "mapped_decision_id",
        "mapped_condition_id", "target_source_span"
    )} for item in registry if item.get("split") == "guidance"]
    return {
        "pair_id": pair_id,
        "seeds": [row["seed"] for row in rows],
        "detected_predicate_families": sorted({
            FAMILIES.get(str(item.get("operator_id")), str(item.get("operator_id")))
            for item in inventory if item.get("operator_id")
        }),
        "guidance_mutants_total": sum(item.get("split") == "guidance" for item in registries),
        "valid_mutants": len(supported),
        "semantic_mappings": mappings,
        "baseline_killed": killed,
        "baseline_survived": survived,
        "supported_survivors": supported_survivors,
        "planner_invocations": supported_survivors,
        "candidates_generated": len(generated),
        "candidates_domain_valid": sum(event.get("domain_verdict") == "VALID" for event in evaluated),
        "output_different": sum(event.get("output_different") is True for event in evaluated),
        "regression_assertions_created": sum(event.get("assertion_created") is True for event in evaluated),
        "gate_accepted": gate_accepted,
        "baseline_suite_hash": baseline_hashes,
        "enhanced_suite_hash": enhanced_hashes,
        "suite_changed_runs": changed,
        "rejection_reasons": dict(Counter(
            str(event.get("rejection_reason")) for event in evaluated
            if event.get("rejection_reason")
        )),
        "final_status": status,
    }


def _write_report(per_pair: list[dict], output: Path) -> None:
    lines = [
        "# Loop B v2 development-pair validation", "",
        "Development evidence only. Buggy replay was not executed and buggy output was not used.", "",
        "| Pair | Families | Guidance | Valid | Killed | Survived | Supported survivors | Candidates | Output diff | Assertions | Accepted | Suite changed | Status |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in per_pair:
        lines.append(
            f"| {row['pair_id']} | {', '.join(row['detected_predicate_families']) or 'none'} | "
            f"{row['guidance_mutants_total']} | {row['valid_mutants']} | "
            f"{row['baseline_killed']} | {row['baseline_survived']} | "
            f"{row['supported_survivors']} | {row['candidates_generated']} | "
            f"{row['output_different']} | {row['regression_assertions_created']} | "
            f"{row['gate_accepted']} | {row['suite_changed_runs']} | {row['final_status']} |"
        )
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run_fixed_only(manifest: dict, pair_id: str, seed: int, events_path: Path) -> dict:
    pair = PAIR_REGISTRY[pair_id]
    context = GenerationPhaseContext(
        pair, ContainerAdapter(pair), seed, manifest["budget"], str(events_path.resolve())
    )
    baseline_tests, baseline_meta = generate(context, False)
    enhanced_tests, enhanced_meta = generate(context, True)
    try:
        baseline = freeze_suite(context, baseline_tests)
        enhanced = freeze_suite(context, enhanced_tests)
        baseline_id, enhanced_id = baseline.suite_hash, enhanced.suite_hash
        stop_reason = enhanced_meta.get("stop_reason", "completed")
    except MethodNoValidBaseline:
        baseline_id = enhanced_id = None
        stop_reason = "METHOD_NO_VALID_BASELINE"
    return {
        "pair_id": pair_id,
        "seed": seed,
        "baseline_suite_id": baseline_id,
        "enhanced_suite_id": enhanced_id,
        "stop_reason": stop_reason,
        "generation": {"baseline": baseline_meta, "enhanced": enhanced_meta},
        "buggy_feedback_used_for_generation": False,
        "buggy_replay_executed": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--pilot-report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit("DEVELOPMENT_OUTPUT_ALREADY_EXISTS")
    args.output.mkdir(parents=True)
    events_path = args.output / "candidate_events.jsonl"
    selected = select_seeds(args.pilot_report)
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    all_rows = []
    for pair_id in PAIRS:
        for seed in selected[pair_id]:
            all_rows.append(_run_fixed_only(manifest, pair_id, seed, events_path))
    events = _events(events_path)
    per_pair = [_summarize(pair, [row for row in all_rows if row["pair_id"] == pair], events)
                for pair in PAIRS]
    (args.output / "per_pair.json").write_text(
        json.dumps(per_pair, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (args.output / "before_after.json").write_text(
        json.dumps({row["pair_id"]: {
            "baseline_suite_hash": row["baseline_suite_hash"],
            "enhanced_suite_hash": row["enhanced_suite_hash"],
            "suite_changed_runs": row["suite_changed_runs"],
        } for row in per_pair}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _write_report(per_pair, args.output)
    print(json.dumps({"status": "COMPLETED", "runs": len(all_rows)}, indent=2))


if __name__ == "__main__":
    main()
