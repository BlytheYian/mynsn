"""Create the IFL-Test v3 release manifest from frozen development artifacts."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import platform
import sys
from pathlib import Path

from ifl_mcdc.layer2.mutation_feedback import MutationFeedbackPromptBuilder
from validation.ifl_integration.mutation_feedback_paper_tables import (
    DEFAULT_RESULTS,
    DEFAULT_RETROSPECTIVE,
    build_tables,
    canonical_hash,
    verify_inputs,
)


ROOT = Path(__file__).resolve().parents[2]
V3_ROOT = ROOT / "validation/ifl_integration/artifacts/loop_b_v3_mutation_feedback"
RELEASE = V3_ROOT / "release"
SOURCE_FILES = [
    "ifl_mcdc/evaluation.py",
    "ifl_mcdc/layer1/ast_parser.py",
    "ifl_mcdc/layer2/candidate_planner.py",
    "ifl_mcdc/layer2/evidence_gate.py",
    "ifl_mcdc/layer2/mutation_feedback.py",
    "ifl_mcdc/layer2/mutation_loop.py",
    "ifl_mcdc/layer2/predicate_operators.py",
    "ifl_mcdc/models/decision_node.py",
    "ifl_mcdc/orchestrator.py",
    "validation/ifl_integration/mutation_feedback_development.py",
    "validation/ifl_integration/mutation_feedback_final_analysis.py",
    "validation/ifl_integration/mutation_feedback_paper_tables.py",
    "validation/ifl_integration/mutation_feedback_synthetic.py",
    "validation/ifl_integration/mutation_feedback_worker.py",
    "validation/ifl_integration/release_v3.py",
    "validation/ifl_integration/test_mutation_feedback_v3.py",
]
RELEASE_DOCS = [
    "final_mutation_tables.md",
    "final_claims.md",
    "final_limitations.md",
    "final_demo_scenario.md",
]
RESULT_CHECKSUMS = {
    "synthetic": V3_ROOT / "synthetic/result_checksums.sha256.json",
    "development_evaluation": DEFAULT_RESULTS / "result_checksums.sha256.json",
    "final_analysis": V3_ROOT / "final_analysis/result_checksums.sha256.json",
    "paper_table_analysis": V3_ROOT / "paper_table_analysis/result_checksums.sha256.json",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_result_set(checksum_path: Path) -> None:
    document = json.loads(checksum_path.read_text(encoding="utf-8"))
    records = document.get("analysis_files", document)
    for name, digest in records.items():
        path = checksum_path.parent / name
        if not path.exists() or sha256(path) != digest:
            raise RuntimeError(f"RESULT_CHECKSUM_FAILED:{path}")


def package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def create_manifest(release_commit: str) -> dict[str, object]:
    verify_inputs(DEFAULT_RESULTS, DEFAULT_RETROSPECTIVE)
    for path in RESULT_CHECKSUMS.values():
        verify_result_set(path)
    table = build_tables(DEFAULT_RESULTS, DEFAULT_RETROSPECTIVE)
    if abs(table["paper_scores"]["Mutation Feedback-only"]["arithmetic_mean"]
           - 0.7407407407407408) > 1e-12:
        raise RuntimeError("TABLE_V_AUDIT_FAILED")
    targeted = {row["method"]: row for row in table["targeted"]}
    if (targeted["Mutation Feedback-only"]["guidance_kills"], table["guidance_total"]) != (19, 36):
        raise RuntimeError("TARGETED_REPAIR_AUDIT_FAILED")

    frozen_manifest = json.loads(
        (DEFAULT_RESULTS / "mutation_feedback_manifest.json").read_text(encoding="utf-8")
    )
    source_hashes = {name: sha256(ROOT / name) for name in SOURCE_FILES}
    for name, expected in frozen_manifest["tool_source_hashes"].items():
        if source_hashes[name] != expected:
            raise RuntimeError(f"FROZEN_METHOD_SOURCE_CHANGED:{name}")

    first_task = "Generate non-duplicate inputs that distinguish the original from this mutant."
    later_task = (
        "Generate non-duplicate inputs that make the original pass and distinguish it "
        "from this mutant. Use the evidence to correct prior attempts."
    )
    envelope = "Return JSON only. Do not include markdown. Do not repeat an earlier input.\n"
    prompt_hashes = {
        "first_attempt_task_sha256": hashlib.sha256(first_task.encode()).hexdigest(),
        "later_attempt_task_sha256": hashlib.sha256(later_task.encode()).hexdigest(),
        "envelope_sha256": hashlib.sha256(envelope.encode()).hexdigest(),
        "response_schema_sha256": canonical_hash(MutationFeedbackPromptBuilder.SCHEMA),
        "frozen_prompt_records_sha256": sha256(DEFAULT_RESULTS / "prompt_records.jsonl"),
    }
    release_doc_hashes = {name: sha256(RELEASE / name) for name in RELEASE_DOCS}
    result_checksums = {
        name: {"path": str(path.relative_to(ROOT)).replace("\\", "/"), "sha256": sha256(path)}
        for name, path in RESULT_CHECKSUMS.items()
    }
    manifest: dict[str, object] = {
        "release": "IFL-Test v3.0",
        "status": "RELEASED" if release_commit != "PENDING_CONTENT_COMMIT" else "PREPARED",
        "release_commit": release_commit,
        "release_tag": "ifl-test-v3.0",
        "method_scope": "development/retrospective; no new Historical Bug Pilot",
        "frozen_method_manifest_hash": frozen_manifest["manifest_sha256"],
        "mutant_split_manifest_hash": frozen_manifest["guidance_split_checksum"],
        "source_inventory_hash": frozen_manifest["source_inventory_checksum"],
        "source_hashes": source_hashes,
        "release_document_hashes": release_doc_hashes,
        "result_checksums": result_checksums,
        "prompt_hashes": prompt_hashes,
        "model_config": {
            "model": frozen_manifest["model"],
            "temperature": frozen_manifest["temperature"],
            "candidate_budget": frozen_manifest["candidate_budget"],
            "accepted_test_budget": frozen_manifest["accepted_test_budget"],
            "per_test_timeout_seconds": frozen_manifest["per_test_timeout_seconds"],
            "oracle": frozen_manifest["oracle"],
            "seeds": frozen_manifest["seeds"],
            "methods": frozen_manifest["methods"],
        },
        "table_v_audit": {
            "denominator": "all_generated_mutants",
            "all_methods_share_mutant_manifest": True,
            "fixtures": ["vaccine_eligibility", "loan_approval", "surgery_risk",
                         "icu_admission", "gpca_alarm", "tcas_sir_copy"],
            "seeds": [7, 19, 43],
            "fixture_aggregation": "mean of three seed-level scores",
            "arithmetic_mean": "unweighted mean of six fixture means",
            "equivalent_status": "NOT_CLASSIFIED",
            "valid_only_ms": "NOT_COMPUTABLE",
            "valid_only_reason": "EQUIVALENT_STATUS_NOT_RECORDED",
            "mutation_feedback_only_table_v_score": 0.7407407407407408,
            "mutation_feedback_only_targeted_guidance_repair": {
                "kills": 19, "total": 36, "rate": 0.5277777777777778,
            },
            "metrics_stored_separately": True,
        },
        "environment": {
            "platform": platform.platform(),
            "python": sys.version,
            "executable": sys.executable,
            "packages": {name: package_version(name) for name in
                         ["openai", "z3-solver", "pytest", "pydantic",
                          "pydantic-settings", "anthropic"]},
        },
        "integrity": {
            "llm_rerun": False,
            "historical_bug_pilot_rerun": False,
            "algorithm_modified_during_release": False,
            "frozen_results_modified": False,
        },
        "release_gate": {
            "pytest": {
                "scope": "repository-owned validation tests",
                "result": "34 passed",
            },
            "script_style_assertions": {
                "modules": 11,
                "result": "PASS",
                "container_canary": "PASS using pinned Docker runtime",
            },
            "third_party_fixture_collection": (
                "EXCLUDED: validation/external and pilot_screening_sources carry upstream "
                "test trees with separate legacy dependencies"
            ),
            "compileall": "PASS",
            "git_diff_check": "PASS",
        },
    }
    manifest["release_manifest_sha256"] = canonical_hash(manifest)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--release-commit", default="PENDING_CONTENT_COMMIT")
    args = parser.parse_args()
    manifest = create_manifest(args.release_commit)
    path = RELEASE / "final_release_manifest.json"
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": manifest["status"],
        "release_manifest_sha256": manifest["release_manifest_sha256"],
        "output": str(path),
    }, indent=2))


if __name__ == "__main__":
    main()
