"""Freeze the six-benchmark retrospective inventory without running experiments."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import subprocess
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from ifl_mcdc.layer1.ast_parser import ASTParser
from ifl_mcdc.layer2.mutation_loop import build_predicate_registry
from ifl_mcdc.layer2.predicate_operators import InputContract


ROOT = Path(__file__).resolve().parents[2]
HISTORICAL_COMMIT = "a0794691bfff0a081f9ebb935cb4b2a28dd65d37"
HISTORICAL_REMOTE = "https://github.com/BlytheYian/mynsn_ex.git"
BENCHMARKS = (
    "vaccine_eligibility", "loan_approval", "surgery_risk",
    "icu_admission", "gpca_alarm", "tcas_sir_copy",
)
SOURCE_PATHS = {
    "vaccine_eligibility": "tests/fixtures/vaccine_eligibility.py",
    "loan_approval": "tests/fixtures/loan_approval.py",
    "surgery_risk": "tests/fixtures/surgery_risk.py",
    "icu_admission": "tests/fixtures/icu_admission.py",
    "gpca_alarm": "tests/fixtures/gpca_alarm.py",
    "tcas_sir_copy": "tests/fixtures/tcas_sir copy.py",
}
PREPARATION_SOURCES = (
    "ifl_mcdc/layer1/ast_parser.py",
    "ifl_mcdc/layer2/mutation_loop.py",
    "ifl_mcdc/layer2/predicate_operators.py",
    "ifl_mcdc/layer2/mutant_registry.py",
    "ifl_mcdc/layer2/evidence_gate.py",
    "ifl_mcdc/evaluation.py",
    "validation/ifl_integration/retrospective_benchmark_prepare.py",
)


def canonical_hash(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=repr)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def git_show(path: str) -> str:
    return subprocess.run(
        ["git", "show", f"{HISTORICAL_COMMIT}:{path}"], cwd=ROOT,
        check=True, capture_output=True, text=True, encoding="utf-8",
    ).stdout


def historical_configs() -> dict:
    tree = ast.parse(git_show("run_experiments3.py"))
    for node in tree.body:
        value = None
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "FIXTURE_CONFIGS"
                for target in node.targets):
            value = node.value
        elif (isinstance(node, ast.AnnAssign)
              and isinstance(node.target, ast.Name)
              and node.target.id == "FIXTURE_CONFIGS"):
            value = node.value
        if value is not None:
            configs = ast.literal_eval(value)
            return {name: configs[name] for name in BENCHMARKS}
    raise RuntimeError("HISTORICAL_FIXTURE_CONFIGS_NOT_FOUND")


def split_mutants(benchmark_id: str, mutants: list[dict], seed: int) -> list[dict]:
    """Stable half split ordered by operator, decision, location and seed hash."""
    ordered = sorted(mutants, key=lambda row: (
        row["operator_id"], row["decision_id"], tuple(row["ast_span"]),
        canonical_hash([seed, benchmark_id, row["mutant_id"]]),
    ))
    rows = []
    for index, mutant in enumerate(ordered):
        split = "guidance" if index % 2 == 0 else "heldout"
        rows.append({
            "mutant_id": mutant["mutant_id"], "split": split,
            "stratum": {
                "operator": mutant["operator_id"],
                "decision": mutant["decision_id"],
                "location": mutant["ast_span"],
            },
        })
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit("RETROSPECTIVE_OUTPUT_ALREADY_EXISTS")
    args.output.mkdir(parents=True)
    sources_dir = args.output / "sources"
    sources_dir.mkdir()

    configs = historical_configs()
    inventory = []
    pools = []
    split_rows = []
    for benchmark_id in BENCHMARKS:
        config = configs[benchmark_id]
        historical_path = SOURCE_PATHS[benchmark_id]
        source = git_show(historical_path)
        snapshot = sources_dir / f"{benchmark_id}.py"
        snapshot.write_bytes(source.encode("utf-8"))
        parser_impl = ASTParser()
        decisions = parser_impl.parse_file(snapshot)
        types = dict(config["domain_types"])
        bounds = dict(config.get("domain_bounds", {}))
        contract = InputContract(types=types, bounds=bounds)
        mutants, predicate_inventory = build_predicate_registry(
            source, decisions, contract, 10_000, config["func_name"]
        )
        mutant_rows = []
        for mutant in mutants:
            row = asdict(mutant)
            mutant_rows.append({
                "mutant_id": row["mutant_id"],
                "operator": row["operator"],
                "operator_id": row["operator_id"],
                "ast_span": list(row["target_source_span"]),
                "function": row["function_id"],
                "decision_id": row["mapped_decision_id"],
                "condition_id": row["mapped_condition_id"],
                "mapping_status": row["mapping_status"],
                "validity": "STATIC_VALID" if row["mapping_status"] == "MAPPED" else "INVALID_MAPPING",
                "equivalent_status": "UNKNOWN_NOT_EXECUTED",
                "input_contract_support": "SUPPORTED",
                "original_expression": row["original_expression"],
                "mutated_expression": row["mutated_expression"],
                "source_sha256": hashlib.sha256(row["source"].encode("utf-8")).hexdigest(),
            })
        split = split_mutants(benchmark_id, mutant_rows, 20260920)
        split_rows.append({"benchmark_id": benchmark_id, "assignments": split})
        pools.append({
            "benchmark_id": benchmark_id,
            "mutants": mutant_rows,
            "predicate_inventory": predicate_inventory,
            "valid_mutants": sum(row["validity"] == "STATIC_VALID" for row in mutant_rows),
            "equivalent_mutants": None,
            "equivalent_status": "NOT_EVALUATED",
        })
        inventory.append({
            "benchmark_id": benchmark_id,
            "historical_commit": HISTORICAL_COMMIT,
            "historical_source_path": historical_path,
            "source_snapshot": snapshot.relative_to(args.output).as_posix(),
            "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "target_function": config["func_name"],
            "input_contract": {"types": types, "bounds": bounds},
            "oracle_contract": {
                "kind": "historical_original_output_snapshot",
                "assertion": "exact return type and exact scalar value",
                "fixed_original_must_pass": True,
                "allowed_exceptions": [],
            },
            "original_llm_only_suite": None,
            "original_ifl_loop_a_suite": None,
            "original_mcdc_coverage": None,
            "original_mutation_operators": {
                "tool": "mutmut 3.x default generated inventory",
                "exact_operator_inventory": None,
                "status": "MISSING_UNTRACKED_RESULTS",
            },
            "original_mutant_counts": {
                "valid": None, "equivalent": None, "unsupported": None,
                "status": "MISSING_UNTRACKED_RESULTS",
            },
            "original_mutation_kill_definition": (
                "Original pytest baseline passes; mutant is reported killed by mutmut "
                "under assertions of exact original scalar return type and value"
            ),
            "original_mutation_kill_semantics": "ORIGINAL_PASS_MUTANT_FAIL",
            "output_difference_alone_was_kill": False,
            "original_mutation_result": None,
            "historical_data_status": "NOT_RECONSTRUCTABLE_FROM_TRACKED_HISTORY",
            "missing_evidence": [
                "results/experiment3 raw_results.jsonl",
                "per-run llm_candidates.json",
                "per-run ifl_result.json",
                "mutation_results*.json and mutant_bank.json",
            ],
        })

    split_manifest = {
        "version": "retrospective-mutant-split-v1",
        "seed": 20260920,
        "algorithm": "stable alternating assignment after operator/decision/location ordering",
        "heldout_use": "evaluation only after all suites are frozen",
        "benchmarks": split_rows,
    }
    split_manifest["checksum"] = canonical_hash(split_manifest)
    inventory_doc = {
        "scope": "development/retrospective; not new external validation",
        "historical_experiment_source": f"{HISTORICAL_COMMIT}:run_experiments3.py",
        "historical_results_directory_present": False,
        "historical_results_explanation": "results/ was gitignored and is absent locally and from tracked history",
        "benchmarks": inventory,
    }
    inventory_doc["checksum"] = canonical_hash(inventory_doc)
    pool_doc = {
        "version": "loop-b-v2-retrospective-pool-v1",
        "generation_status": "STATIC_ONLY_NO_LOOP_B_EXECUTION",
        "historical_bank_status": "NOT_THE_ORIGINAL_MUTMUT_BANK",
        "purpose": "current Loop B v2 support inventory for planning only",
        "benchmarks": pools,
        "split_manifest_checksum": split_manifest["checksum"],
    }
    pool_doc["checksum"] = canonical_hash(pool_doc)

    metric_audit = {
        "historical_source_commit": HISTORICAL_COMMIT,
        "historical_remote": HISTORICAL_REMOTE,
        "coverage": {
            "name": "feasible MC/DC obligation coverage",
            "formula": "covered feasible directional pairs / all feasible directional pairs",
            "infeasible_policy": "Z3-precomputed infeasible T2F/F2T pairs are removed from the denominator",
            "source": "run_experiments3.py::_compute_coverage",
            "historical_values_available": False,
        },
        "mutation": {
            "tool": "mutmut 3.x",
            "oracle": "frozen original scalar return value and exact return type",
            "precondition": "the generated pytest suite passes on the original program",
            "kill_definition": "Original PASS and Mutant FAIL as reported killed by mutmut",
            "output_difference_alone_is_kill": False,
            "score_formula": "killed / all generated mutants",
            "equivalent_mutants_excluded": False,
            "timeout_as_kill": False,
            "unresolved_policy": "mutation_score is null",
            "comparability_condition": "bank_id must match across compared suites",
            "sources": ["mutation_worker.py", "mutation_eval.py", "summarize_mutation_results.py"],
            "historical_values_available": False,
        },
        "suite_sources": {
            "llm_only": "details/.../llm_candidates.json::domain_valid_cases",
            "ifl_loop_a": "details/.../test_suite_corrected.json or ifl_result.json::result.test_suite",
            "available": False,
        },
        "conclusion": "METRIC_DEFINITIONS_VERIFIED_VALUES_MISSING",
    }
    metric_audit["checksum"] = canonical_hash(metric_audit)

    current_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
        capture_output=True, text=True,
    ).stdout.strip()
    source_hashes = {
        path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest()
        for path in PREPARATION_SOURCES if (ROOT / path).is_file()
    }
    manifest = {
        "status": "FROZEN",
        "execution_status": "BLOCKED_MISSING_HISTORICAL_SUITES_AND_RESULTS",
        "protocol_version": "loop-b-v2-retrospective-v1",
        "frozen_at": datetime.now(timezone.utc).isoformat(),
        "scope": "six historical IFL-MCDC development/retrospective benchmarks",
        "external_validation_claim_allowed": False,
        "historical_remote": HISTORICAL_REMOTE,
        "historical_remote_head_verified": HISTORICAL_COMMIT,
        "historical_commit": HISTORICAL_COMMIT,
        "tool_commit": current_commit,
        "tool_source_hashes": source_hashes,
        "benchmarks": [{
            "benchmark_id": row["benchmark_id"],
            "source_sha256": row["source_sha256"],
            "target_function": row["target_function"],
        } for row in inventory],
        "methods": ["llm_only", "loop_a", "loop_a_boundary", "loop_a_loop_b_v2"],
        "seeds": [7, 19, 43],
        "budget": {
            "max_additional_tests": 3,
            "max_candidate_evaluations": 8,
            "runtime_timeout_seconds": 45,
            "provenance": "existing IFL-integration-1 protocol",
            "same_for_boundary_and_loop_b_v2": True,
        },
        "oracle_contract": "exact original scalar return type and value; Original must pass",
        "evidence_gate_changes_allowed": False,
        "heldout_feedback_allowed": False,
        "heldout_evaluation_phase": "only after suite freeze",
        "inventory_checksum": inventory_doc["checksum"],
        "mutant_pool_checksum": pool_doc["checksum"],
        "mutant_split_manifest_checksum": split_manifest["checksum"],
        "metric_definition_audit_checksum": metric_audit["checksum"],
        "required_before_execution": [
            "provide and checksum historical LLM-only suites",
            "provide and checksum historical IFL/Loop-A suites",
            "provide original MC/DC and mutation result records, or formally amend protocol to regenerate all methods",
        ],
        "results_reused": False,
        "experiment_started": False,
    }
    manifest["manifest_sha256"] = canonical_hash(manifest)

    total_mutants = sum(len(row["mutants"]) for row in pools)
    rows = []
    for item, pool in zip(inventory, pools, strict=True):
        rows.append(
            f"| {item['benchmark_id']} | `{item['target_function']}` | "
            f"{len(pool['mutants'])} | missing | missing | missing |"
        )
    report = "\n".join([
        "# Loop B v2 retrospective preparation",
        "",
        "## Decision",
        "",
        "The six benchmark sources and historical metric definitions are verified, but the full "
        "experiment is blocked. The remote repository tracks the implementation and fixtures while "
        "`results/` is ignored; the original generated suites, per-run MC/DC values, and mutmut banks "
        "are therefore unavailable.",
        "",
        "No retrospective benchmark execution has started.",
        "",
        "## Provenance",
        "",
        f"- Remote: `{HISTORICAL_REMOTE}`",
        f"- Remote `master`/HEAD verified at: `{HISTORICAL_COMMIT}`",
        "- The same commit exists in the current repository history.",
        "- Exactly six fixtures are declared by `run_experiments3.py`.",
        "",
        "## Inventory status",
        "",
        "| benchmark | target | current Loop B v2 static mutants | original suite | original MC/DC | original mutation result |",
        "|---|---|---:|---|---|---|",
        *rows,
        "",
        f"The {total_mutants} statically reconstructed mutants describe current Loop B v2 support. "
        "They are not the missing historical mutmut bank and cannot reconstruct the old mutation scores.",
        "",
        "## Verified historical definitions",
        "",
        "- MC/DC was computed as covered feasible directional pairs divided by all feasible directional pairs; "
        "Z3-marked infeasible pairs were excluded from the denominator.",
        "- Mutation required the original generated pytest suite to pass.",
        "- A kill meant `Original PASS / Mutant FAIL` under exact scalar value and exact return-type assertions.",
        "- Output difference alone was not counted as a kill.",
        "- Mutation score was `killed / all generated mutants`; equivalent mutants were not automatically excluded, "
        "timeouts were not kills, and unresolved runs had a null score.",
        "- Mutation results were comparable only when the complete `bank_id` matched.",
        "",
        "## Missing evidence",
        "",
        "- `results/experiment3/full/<model>/raw_results.jsonl`",
        "- per-run `llm_candidates.json`",
        "- per-run `ifl_result.json` and corrected suites",
        "- `mutation_results*.json`, `mutant_bank.json`, and per-mutant statuses",
        "",
        "## Freeze state",
        "",
        "`retrospective_manifest.frozen.json` is frozen with execution status "
        "`BLOCKED_MISSING_HISTORICAL_SUITES_AND_RESULTS`. It fixes the six sources, current static "
        "inventory, split, budgets, seeds, oracle rules, and no-held-out-feedback rule, but it does "
        "not authorize execution while the historical comparison inputs are absent.",
        "",
        "To proceed without the missing result directory, a separate protocol version would have to "
        "regenerate LLM-only and Loop-A suites under one fixed contemporary environment; those would "
        "be reconstructed results, not the original paper measurements.",
        "",
    ])

    documents = {
        "benchmark_inventory.json": inventory_doc,
        "metric_definition_audit.json": metric_audit,
        "mutant_pool.json": pool_doc,
        "mutant_split_manifest.json": split_manifest,
        "retrospective_manifest.frozen.json": manifest,
    }
    for name, document in documents.items():
        (args.output / name).write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    (args.output / "report.md").write_text(report, encoding="utf-8")
    print(json.dumps({
        "status": "FROZEN_BLOCKED",
        "benchmarks": len(inventory),
        "mutants": sum(len(row["mutants"]) for row in pools),
        "manifest_sha256": manifest["manifest_sha256"],
        "experiment_started": False,
    }, indent=2))


if __name__ == "__main__":
    main()
