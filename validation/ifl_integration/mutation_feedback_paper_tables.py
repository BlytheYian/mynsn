"""Build paper-style mutation tables from frozen Loop B v3 development results.

This module is analysis-only.  It verifies and reads existing artifacts, writes to
a new output directory, and never generates tests or executes a benchmark.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RESULTS = ROOT / (
    "validation/ifl_integration/artifacts/loop_b_v3_mutation_feedback/"
    "development_evaluation_final_retry1"
)
DEFAULT_RETROSPECTIVE = ROOT / (
    "validation/ifl_integration/artifacts/loop_b_v2_retrospective_rebuild"
)
DEFAULT_OUTPUT = ROOT / (
    "validation/ifl_integration/artifacts/loop_b_v3_mutation_feedback/"
    "paper_table_analysis"
)

FIXTURES = [
    "vaccine_eligibility",
    "loan_approval",
    "surgery_risk",
    "icu_admission",
    "gpca_alarm",
    "tcas_sir_copy",
]
PAPER_COLUMNS = [
    "vaccine_eligibility",
    "loan_approval",
    "surgery_risk",
    "icu_admission",
    "gpca_alarm",
    "tcas_sir",
]
PAPER_NAME = {**{name: name for name in FIXTURES}, "tcas_sir_copy": "tcas_sir"}
METHODS = [
    ("Loop A Baseline", None),
    ("Random", "random_augmentation"),
    ("Boundary", "boundary_typed_witness"),
    ("LLM one-shot", "llm_one_shot_mutant_prompt"),
    ("Mutation Feedback-only", "mutation_feedback_only"),
    ("Feedback + Execution Evidence", "mutation_feedback_llm"),
]
INPUT_FILES = [
    "mutation_feedback_manifest.json",
    "per_mutant.json",
    "heldout_secondary_results.json",
    "method_comparison.json",
    "targeted_mutation_results.json",
    "result_checksums.sha256.json",
]
OUTPUT_FILES = [
    "paper_style_mutation_table.csv",
    "paper_style_mutation_table.md",
    "valid_only_mutation_table.csv",
    "mutation_delta_vs_loop_a.csv",
    "targeted_repair_table.csv",
    "heldout_table.csv",
    "table_comparison_report.md",
]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def fmt(value: float) -> str:
    return f"{value:.6f}"


def pct(value: float) -> str:
    return f"{value * 100:.2f}%"


def git_commit() -> str:
    process = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, capture_output=True, check=True
    )
    return process.stdout.strip()


def verify_inputs(results: Path, retrospective: Path) -> dict[str, str]:
    expected = read_json(results / "result_checksums.sha256.json")
    for name, digest in expected.items():
        actual = sha256(results / name)
        if actual != digest:
            raise ValueError(f"Frozen result checksum mismatch: {name}")

    frozen = {}
    for name in INPUT_FILES:
        path = results / name
        if not path.exists():
            raise FileNotFoundError(path)
        frozen[f"results/{name}"] = sha256(path)
    for name in ["benchmark_inventory.json", "mutant_pool.json", "mutant_split_manifest.json"]:
        path = retrospective / name
        if not path.exists():
            raise FileNotFoundError(path)
        frozen[f"retrospective/{name}"] = sha256(path)

    manifest = read_json(results / "mutation_feedback_manifest.json")
    unsigned = dict(manifest)
    recorded_manifest_hash = unsigned.pop("manifest_sha256")
    if canonical_hash(unsigned) != recorded_manifest_hash:
        raise ValueError("Mutation-feedback manifest canonical checksum mismatch")

    split = read_json(retrospective / "mutant_split_manifest.json")
    unsigned_split = dict(split)
    recorded_split_hash = unsigned_split.pop("checksum")
    if canonical_hash(unsigned_split) != recorded_split_hash:
        raise ValueError("Mutant split manifest canonical checksum mismatch")
    if manifest["guidance_split_checksum"] != recorded_split_hash:
        raise ValueError("v3 manifest does not reference the supplied mutant split")
    pool = read_json(retrospective / "mutant_pool.json")
    unsigned_pool = dict(pool)
    recorded_pool_hash = unsigned_pool.pop("checksum")
    if canonical_hash(unsigned_pool) != recorded_pool_hash:
        raise ValueError("Mutant pool canonical checksum mismatch")
    return frozen


def build_tables(results: Path, retrospective: Path) -> dict[str, Any]:
    manifest = read_json(results / "mutation_feedback_manifest.json")
    per_mutant = read_json(results / "per_mutant.json")
    heldout = read_json(results / "heldout_secondary_results.json")
    split = read_json(retrospective / "mutant_split_manifest.json")
    inventory = read_json(retrospective / "benchmark_inventory.json")
    pool = read_json(retrospective / "mutant_pool.json")

    split_by_fixture = {row["benchmark_id"]: row for row in split["benchmarks"]}
    inventory_by_fixture = {row["benchmark_id"]: row for row in inventory["benchmarks"]}
    pool_by_fixture = {row["benchmark_id"]: row for row in pool["benchmarks"]}
    seeds = sorted(manifest["seeds"])
    if seeds != sorted({row["seed"] for row in per_mutant}):
        raise ValueError("Seed set differs between manifest and per-mutant results")

    source_hashes: dict[str, str] = {}
    for fixture in FIXTURES:
        item = inventory_by_fixture[fixture]
        source_path = retrospective / item["source_path"]
        actual = sha256(source_path)
        if actual != item["source_sha256"]:
            raise ValueError(f"Source hash mismatch: {fixture}")
        if actual != split_by_fixture[fixture]["source_hash"]:
            raise ValueError(f"Split source hash mismatch: {fixture}")
        source_hashes[PAPER_NAME[fixture]] = actual

        split_row = split_by_fixture[fixture]
        all_ids = {row["mutant_id"] for row in split_row["mutants"]}
        guidance_ids = set(split_row["guidance_mutant_ids"])
        heldout_ids = set(split_row["heldout_mutant_ids"])
        if guidance_ids & heldout_ids or guidance_ids | heldout_ids != all_ids:
            raise ValueError(f"Incomplete or overlapping mutant split: {fixture}")
        if item["valid_mutants"] != len(all_ids):
            raise ValueError(f"Inventory/generated mutant count mismatch: {fixture}")
        pool_ids = {row["mutant_id"] for row in pool_by_fixture[fixture]["mutants"]}
        if pool_ids != all_ids:
            raise ValueError(f"Mutant pool/split ID mismatch: {fixture}")
        if any(row["mapping_status"] != "MAPPED"
               for row in pool_by_fixture[fixture]["mutants"]):
            raise ValueError(f"Unmapped generated mutant in pool: {fixture}")

    manifest_hash = manifest["manifest_sha256"]
    source_bundle_hash = canonical_hash(source_hashes)
    method_hashes = {}
    for display, internal in METHODS:
        method_hashes[display] = canonical_hash(
            {
                "method": internal or "loop_a_baseline",
                "model": manifest["model"],
                "temperature": manifest["temperature"],
                "candidate_budget": manifest["candidate_budget"],
                "accepted_test_budget": manifest["accepted_test_budget"],
                "timeout": manifest["per_test_timeout_seconds"],
                "oracle": manifest["oracle"],
                "seeds": seeds,
                "guidance_split_checksum": manifest["guidance_split_checksum"],
            }
        )

    pm_index: dict[tuple[str, int, str, str], dict[str, Any]] = {}
    for row in per_mutant:
        key = (row["benchmark_id"], row["seed"], row["method"], row["mutant_id"])
        if key in pm_index:
            raise ValueError(f"Duplicate per-mutant row: {key}")
        pm_index[key] = row
    heldout_index = {}
    for row in heldout:
        key = (row["benchmark_id"], row["seed"], row["method"])
        if key in heldout_index:
            raise ValueError(f"Duplicate held-out row: {key}")
        heldout_index[key] = row

    # Derive fixture/seed scores.  Guidance and Held-out remain separate until
    # this deliberate Table-V-compatible whole-pool recombination.
    seed_scores: dict[str, dict[str, list[float]]] = {
        display: defaultdict(list) for display, _ in METHODS
    }
    seed_counts: dict[str, dict[str, list[dict[str, int]]]] = {
        display: defaultdict(list) for display, _ in METHODS
    }
    for fixture in FIXTURES:
        split_row = split_by_fixture[fixture]
        guidance_ids = split_row["guidance_mutant_ids"]
        denominator = len(split_row["mutants"])
        for seed in seeds:
            # Baseline status must be identical across every augmentation method.
            baseline_guidance = 0
            for mutant_id in guidance_ids:
                statuses = {
                    pm_index[(fixture, seed, internal, mutant_id)]["baseline_status"]
                    for _, internal in METHODS
                    if internal is not None
                }
                if len(statuses) != 1:
                    raise ValueError(f"Inconsistent baseline status: {fixture}/{seed}/{mutant_id}")
                baseline_guidance += statuses == {"KILLED"}
            baseline_heldout_values = {
                heldout_index[(fixture, seed, internal)]["baseline_heldout_kills"]
                for _, internal in METHODS
                if internal is not None
            }
            if len(baseline_heldout_values) != 1:
                raise ValueError(f"Inconsistent baseline held-out count: {fixture}/{seed}")
            baseline_heldout = next(iter(baseline_heldout_values))

            for display, internal in METHODS:
                if internal is None:
                    guidance_killed = baseline_guidance
                    heldout_killed = baseline_heldout
                else:
                    guidance_killed = sum(
                        pm_index[(fixture, seed, internal, mutant_id)]["after_status"] == "KILLED"
                        for mutant_id in guidance_ids
                    )
                    heldout_row = heldout_index[(fixture, seed, internal)]
                    if heldout_row["heldout_total"] != len(split_row["heldout_mutant_ids"]):
                        raise ValueError(f"Held-out denominator mismatch: {fixture}/{seed}/{internal}")
                    heldout_killed = heldout_row["heldout_kills_after"]
                killed = guidance_killed + heldout_killed
                if killed > denominator:
                    raise ValueError(f"Kills exceed generated mutants: {fixture}/{seed}/{display}")
                seed_scores[display][fixture].append(killed / denominator)
                seed_counts[display][fixture].append(
                    {
                        "guidance_killed": guidance_killed,
                        "heldout_killed": heldout_killed,
                        "all_generated_mutants": denominator,
                    }
                )

    paper_scores = {}
    for display, _ in METHODS:
        fixture_scores = {
            PAPER_NAME[fixture]: sum(seed_scores[display][fixture]) / len(seeds)
            for fixture in FIXTURES
        }
        fixture_scores["arithmetic_mean"] = sum(fixture_scores.values()) / len(FIXTURES)
        paper_scores[display] = fixture_scores

    baseline_scores = paper_scores["Loop A Baseline"]
    deltas = {
        display: {column: paper_scores[display][column] - baseline_scores[column]
                  for column in PAPER_COLUMNS + ["arithmetic_mean"]}
        for display, _ in METHODS
    }
    best = {}
    for column in PAPER_COLUMNS + ["arithmetic_mean"]:
        best_score = max(paper_scores[display][column] for display, _ in METHODS)
        best[column] = {
            "score": best_score,
            "delta": best_score - baseline_scores[column],
            "methods": [display for display, _ in METHODS
                        if abs(paper_scores[display][column] - best_score) < 1e-12],
        }

    # Targeted repair denominator is the Baseline-surviving Guidance bank.  It
    # is intentionally not the whole generated-mutant denominator above.
    unique_baseline_rows = {}
    for row in per_mutant:
        key = (row["benchmark_id"], row["seed"], row["mutant_id"])
        unique_baseline_rows.setdefault(key, set()).add(row["baseline_status"])
    if any(len(statuses) != 1 for statuses in unique_baseline_rows.values()):
        raise ValueError("Baseline Guidance status differs by method")
    guidance_total = sum(next(iter(statuses)) == "SURVIVED"
                         for statuses in unique_baseline_rows.values())

    targeted = []
    heldout_table = []
    for display, internal in METHODS:
        if internal is None:
            guidance_kills = 0
            heldout_kills = sum(
                next(iter({
                    heldout_index[(fixture, seed, method)]["baseline_heldout_kills"]
                    for _, method in METHODS if method is not None
                }))
                for fixture in FIXTURES for seed in seeds
            )
        else:
            guidance_kills = sum(
                row["incremental_kill"] for row in per_mutant if row["method"] == internal
            )
            heldout_kills = sum(
                row["heldout_kills_after"] for row in heldout if row["method"] == internal
            )
        heldout_total = sum(len(split_by_fixture[fixture]["heldout_mutant_ids"])
                            for fixture in FIXTURES) * len(seeds)
        baseline_heldout = sum(
            next(iter({
                heldout_index[(fixture, seed, method)]["baseline_heldout_kills"]
                for _, method in METHODS if method is not None
            }))
            for fixture in FIXTURES for seed in seeds
        )
        targeted.append(
            {
                "method": display,
                "guidance_kills": guidance_kills,
                "guidance_total": guidance_total,
                "guidance_repair_rate": guidance_kills / guidance_total,
                "heldout_kills": heldout_kills,
                "heldout_total": heldout_total,
                "heldout_kill_rate": heldout_kills / heldout_total,
                "incremental_guidance_kills": guidance_kills,
                "incremental_heldout_kills": heldout_kills - baseline_heldout,
            }
        )
        for fixture in FIXTURES:
            total_per_seed = len(split_by_fixture[fixture]["heldout_mutant_ids"])
            if internal is None:
                kills = []
                for seed in seeds:
                    values = {
                        heldout_index[(fixture, seed, method)]["baseline_heldout_kills"]
                        for _, method in METHODS if method is not None
                    }
                    kills.append(next(iter(values)))
            else:
                kills = [heldout_index[(fixture, seed, internal)]["heldout_kills_after"]
                         for seed in seeds]
            baseline_kills = []
            for seed in seeds:
                values = {
                    heldout_index[(fixture, seed, method)]["baseline_heldout_kills"]
                    for _, method in METHODS if method is not None
                }
                baseline_kills.append(next(iter(values)))
            heldout_table.append(
                {
                    "method": display,
                    "fixture": PAPER_NAME[fixture],
                    "mean_heldout_kills": sum(kills) / len(seeds),
                    "heldout_total_per_seed": total_per_seed,
                    "heldout_kill_rate": None if total_per_seed == 0
                    else sum(kills) / len(seeds) / total_per_seed,
                    "mean_baseline_heldout_kills": sum(baseline_kills) / len(seeds),
                    "mean_incremental_heldout_kills": (
                        sum(kills) - sum(baseline_kills)
                    ) / len(seeds),
                }
            )

    observed = {row["method"]: row["guidance_kills"] for row in targeted}
    expected_targeted = {
        "Random": 1,
        "Boundary": 7,
        "LLM one-shot": 17,
        "Mutation Feedback-only": 19,
        "Feedback + Execution Evidence": 18,
    }
    for method, expected_kills in expected_targeted.items():
        if observed[method] != expected_kills:
            raise ValueError(f"Targeted repair regression for {method}: {observed[method]}")

    return {
        "manifest": manifest,
        "source_hashes": source_hashes,
        "source_bundle_hash": source_bundle_hash,
        "manifest_hash": manifest_hash,
        "method_hashes": method_hashes,
        "seeds": seeds,
        "paper_scores": paper_scores,
        "seed_counts": seed_counts,
        "deltas": deltas,
        "best": best,
        "targeted": targeted,
        "heldout": heldout_table,
        "guidance_total": guidance_total,
        "valid_only_reason": "EQUIVALENT_STATUS_NOT_RECORDED",
    }


def provenance(row: dict[str, Any], data: dict[str, Any], method: str) -> dict[str, Any]:
    return {
        **row,
        "source_bundle_hash": data["source_bundle_hash"],
        "source_hashes_json": json.dumps(data["source_hashes"], sort_keys=True,
                                           separators=(",", ":")),
        "manifest_hash": data["manifest_hash"],
        "method_config_hash": data["method_hashes"].get(method, "NOT_APPLICABLE"),
    }


def write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def render_markdown_table(headers: list[str], rows: list[list[str]]) -> str:
    return "\n".join(
        ["| " + " | ".join(headers) + " |",
         "| " + " | ".join("---" for _ in headers) + " |"]
        + ["| " + " | ".join(row) + " |" for row in rows]
    )


def write_outputs(output: Path, data: dict[str, Any], tool_commit: str) -> None:
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite existing analysis directory: {output}")
    output.mkdir(parents=True)
    meta_fields = ["source_bundle_hash", "source_hashes_json", "manifest_hash", "method_config_hash"]
    score_fields = ["method", *PAPER_COLUMNS, "arithmetic_mean", *meta_fields]

    paper_rows = []
    for display, _ in METHODS:
        row = {"method": display, **{key: fmt(value) for key, value in data["paper_scores"][display].items()}}
        paper_rows.append(provenance(row, data, display))
    write_csv(output / "paper_style_mutation_table.csv", paper_rows, score_fields)

    valid_rows = []
    for display, _ in METHODS:
        row = {"method": display, **{column: "NOT_COMPUTABLE" for column in PAPER_COLUMNS},
               "arithmetic_mean": "NOT_COMPUTABLE",
               "not_computable_reason": data["valid_only_reason"]}
        valid_rows.append(provenance(row, data, display))
    write_csv(
        output / "valid_only_mutation_table.csv", valid_rows,
        ["method", *PAPER_COLUMNS, "arithmetic_mean", "not_computable_reason", *meta_fields],
    )

    delta_rows = []
    for display, _ in METHODS:
        row = {"method": display, **{key: fmt(value) for key, value in data["deltas"][display].items()}}
        delta_rows.append(provenance(row, data, display))
    delta_rows.append(provenance(
        {"method": "BEST_METHOD", **{key: " | ".join(value["methods"])
                                       for key, value in data["best"].items()}},
        data, "BEST_METHOD",
    ))
    delta_rows.append(provenance(
        {"method": "BEST_DELTA", **{key: fmt(value["delta"])
                                      for key, value in data["best"].items()}},
        data, "BEST_DELTA",
    ))
    write_csv(output / "mutation_delta_vs_loop_a.csv", delta_rows, score_fields)

    targeted_rows = []
    targeted_fields = [
        "method", "guidance_kills", "guidance_total", "guidance_repair_rate",
        "heldout_kills", "heldout_total", "heldout_kill_rate",
        "incremental_guidance_kills", "incremental_heldout_kills", *meta_fields,
    ]
    for row in data["targeted"]:
        rendered = dict(row)
        rendered["guidance_repair_rate"] = fmt(rendered["guidance_repair_rate"])
        rendered["heldout_kill_rate"] = fmt(rendered["heldout_kill_rate"])
        targeted_rows.append(provenance(rendered, data, row["method"]))
    write_csv(output / "targeted_repair_table.csv", targeted_rows, targeted_fields)

    heldout_rows = []
    heldout_fields = [
        "method", "fixture", "mean_heldout_kills", "heldout_total_per_seed",
        "heldout_kill_rate", "mean_baseline_heldout_kills",
        "mean_incremental_heldout_kills", *meta_fields,
    ]
    for row in data["heldout"]:
        rendered = dict(row)
        for key in ["mean_heldout_kills", "mean_baseline_heldout_kills",
                    "mean_incremental_heldout_kills"]:
            rendered[key] = fmt(rendered[key])
        rendered["heldout_kill_rate"] = (
            "NOT_APPLICABLE" if rendered["heldout_kill_rate"] is None
            else fmt(rendered["heldout_kill_rate"])
        )
        heldout_rows.append(provenance(rendered, data, row["method"]))
    write_csv(output / "heldout_table.csv", heldout_rows, heldout_fields)

    md_rows = []
    for display, _ in METHODS:
        scores = data["paper_scores"][display]
        md_rows.append([display] + [pct(scores[column]) for column in PAPER_COLUMNS]
                       + [pct(scores["arithmetic_mean"])])
    markdown_table = render_markdown_table(
        ["Method", *PAPER_COLUMNS, "Arithmetic mean"], md_rows
    )
    paper_method_hashes = "\n".join(
        f"- `{name}`: `{digest}`" for name, digest in data["method_hashes"].items()
    )
    (output / "paper_style_mutation_table.md").write_text(
        "# Paper-style Mutation Score Table\n\n"
        "Scores are three-seed means of `killed_mutants / all_generated_mutants`. "
        "The Markdown view renders ratios as percentages; the CSV stores ratios in `[0, 1]`.\n\n"
        + markdown_table
        + "\n\n## Provenance\n\n"
        + f"- Source bundle hash: `{data['source_bundle_hash']}`\n"
        + f"- Manifest hash: `{data['manifest_hash']}`\n"
        + f"- Tool commit: `{tool_commit}`\n"
        + "\nMethod configuration hashes:\n\n"
        + paper_method_hashes
        + "\n",
        encoding="utf-8",
    )

    best_lines = []
    for column in PAPER_COLUMNS + ["arithmetic_mean"]:
        item = data["best"][column]
        best_lines.append(
            f"| {column} | {'; '.join(item['methods'])} | {pct(item['score'])} | {pct(item['delta'])} |"
        )
    source_lines = "\n".join(f"- `{name}`: `{digest}`" for name, digest in data["source_hashes"].items())
    method_hash_lines = "\n".join(
        f"- `{name}`: `{digest}`" for name, digest in data["method_hashes"].items()
    )
    targeted_lines = []
    for row in data["targeted"]:
        targeted_lines.append(
            f"| {row['method']} | {row['guidance_kills']}/{row['guidance_total']} | "
            f"{pct(row['guidance_repair_rate'])} | {row['heldout_kills']}/{row['heldout_total']} | "
            f"{pct(row['heldout_kill_rate'])} | {row['incremental_heldout_kills']:+d} |"
        )

    report = f"""# Loop B v3 Table V Comparison

## Scope and data integrity

This is a read-only conversion of the frozen Loop B v3 development evaluation. It did not generate tests, execute fixtures, change operators, or alter acceptance conditions. The six fixtures are retrospective/development fixtures, and each fixture score is the arithmetic mean of seeds `{data['seeds']}`.

`paper_compatible_ms` recombines the frozen Guidance and Held-out results only for compatibility with a whole-mutant-pool paper table:

```text
killed_mutants / all_generated_mutants
```

The split remained isolated during generation. Held-out outcomes were not used to generate candidates, select strategies, or stop search.

## Paper-compatible Mutation Score

{markdown_table}

The arithmetic mean is the unweighted mean of the six fixture means. It is not the pooled micro-average over all mutants.

## Best method and delta from Loop A

| Fixture | Best method(s) | Score | Delta vs Loop A |
| --- | --- | ---: | ---: |
{chr(10).join(best_lines)}

## Targeted repair remains a separate metric

| Method | Guidance repair | Guidance rate | Held-out kills | Held-out rate | Incremental held-out |
| --- | ---: | ---: | ---: | ---: | ---: |
{chr(10).join(targeted_lines)}

The `19/36` result for Mutation Feedback-only is the rate at which it repaired Baseline-surviving **Guidance mutant-seed targets**. It is not a complete Mutation Score and is not a real-bug detection rate. The Table V-compatible score above instead uses every generated mutant in each fixture/seed, including the frozen Held-out partition after suite freeze.

## Valid-only score is not computable

`valid_only_ms` requires:

```text
killed / (all_generated - equivalent - unsupported)
```

The frozen generated-mutant manifest provides the complete generated denominator and all generated entries are registry-supported, but it does not record a per-mutant equivalent/non-equivalent determination. Consequently every valid-only cell is `NOT_COMPUTABLE` with reason `{data['valid_only_reason']}`. Treating unknown equivalence as zero would be an unsupported estimate.

## Metric boundaries

1. Table V-compatible Mutation Score and targeted Guidance repair rate use different populations and cannot be compared as if they were the same metric.
2. `19/36` must not be described as complete Mutation Score.
3. Guidance repair rate must not be described as historical or real-bug detection rate.
4. Held-out results remain separately reported in `heldout_table.csv`; their weak transfer is secondary evidence.
5. These are development/retrospective results, not fresh external validation.

## Provenance

- Tool commit: `{tool_commit}`
- v3 manifest hash: `{data['manifest_hash']}`
- Source bundle hash: `{data['source_bundle_hash']}`
- Model: `{data['manifest']['model']}`
- Temperature: `{data['manifest']['temperature']}`
- Candidate budget: `{data['manifest']['candidate_budget']}`
- Accepted-test budget: `{data['manifest']['accepted_test_budget']}`
- Oracle: `{data['manifest']['oracle']}`

Fixture source hashes:

{source_lines}

Method configuration hashes:

{method_hash_lines}

Every CSV row includes the manifest hash, source bundle/hash map, and the corresponding method configuration hash. `result_checksums.sha256.json` records the new analysis-file hashes and the unchanged frozen-input hashes.
"""
    (output / "table_comparison_report.md").write_text(report, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    parser.add_argument("--retrospective", type=Path, default=DEFAULT_RETROSPECTIVE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    before = verify_inputs(args.results, args.retrospective)
    tool_commit = git_commit()
    data = build_tables(args.results, args.retrospective)
    write_outputs(args.output, data, tool_commit)
    after = verify_inputs(args.results, args.retrospective)
    if before != after:
        raise RuntimeError("Frozen input artifacts changed during analysis")

    checksums = {
        "analysis_files": {name: sha256(args.output / name) for name in OUTPUT_FILES},
        "frozen_input_files": before,
        "provenance": {
            "tool_commit": tool_commit,
            "manifest_hash": data["manifest_hash"],
            "source_hashes": data["source_hashes"],
            "source_bundle_hash": data["source_bundle_hash"],
            "method_config_hashes": data["method_hashes"],
        },
    }
    (args.output / "result_checksums.sha256.json").write_text(
        json.dumps(checksums, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(json.dumps({
        "status": "COMPLETE",
        "output": str(args.output),
        "manifest_hash": data["manifest_hash"],
        "valid_only_ms": "NOT_COMPUTABLE",
    }, indent=2))


if __name__ == "__main__":
    main()
