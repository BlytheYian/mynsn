"""Read-only kill-overlap analysis for the frozen retrospective results."""
from __future__ import annotations

import csv
import hashlib
import json
import statistics
from itertools import combinations
from pathlib import Path


METHODS = ("llm_only", "loop_a", "loop_a_boundary", "loop_a_loop_b_v2")


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def dump(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def verify_checksums(results: Path) -> dict[str, bool]:
    expected = load(results / "result_checksums.sha256.json")
    return {name: hashlib.sha256((results / name).read_bytes()).hexdigest() == digest
            for name, digest in expected.items()}


def main(results: Path, experiment_root: Path, output: Path) -> None:
    if output.exists():
        raise SystemExit("OVERLAP_OUTPUT_ALREADY_EXISTS")
    before = verify_checksums(results)
    if not all(before.values()):
        raise RuntimeError("SOURCE_RESULT_CHECKSUM_FAILED")
    output.mkdir(parents=True)

    with (results / "per_seed.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    pools = load(experiment_root / "mutant_pool.json")["benchmarks"]
    splits = load(experiment_root / "mutant_split_manifest.json")["benchmarks"]
    metadata = {}
    for pool in pools:
        for mutant in pool["mutants"]:
            metadata[(pool["benchmark_id"], mutant["mutant_id"])] = mutant
    heldout = {}
    for split in splits:
        for mutant_id in split["heldout_mutant_ids"]:
            heldout[(split["benchmark_id"], mutant_id)] = metadata[(split["benchmark_id"], mutant_id)]

    by_run = {(row["benchmark_id"], int(row["seed"]), row["method"]): row for row in rows}
    matrix = []
    for benchmark, mutant_id in heldout:
        mutant = heldout[(benchmark, mutant_id)]
        for seed in sorted({int(row["seed"]) for row in rows if row["benchmark_id"] == benchmark}):
            record = {
                "benchmark_id": benchmark, "seed": seed, "mutant_id": mutant_id,
                "operator": mutant["operator"], "source_location": ":".join(map(str, mutant["ast_span"])),
                "decision_id": mutant["decision_id"], "condition_id": mutant["condition_id"],
            }
            for method in METHODS:
                killed = set(filter(None, by_run[(benchmark, seed, method)]["heldout_killed_ids"].split(";")))
                record[method] = int(mutant_id in killed)
            matrix.append(record)
    with (output / "heldout_kill_matrix.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(matrix[0]))
        writer.writeheader()
        writer.writerows(matrix)

    sets = {method: {
        (row["benchmark_id"], row["seed"], row["mutant_id"])
        for row in matrix if row[method]
    } for method in METHODS}
    exclusive = {method: sorted(sets[method] - set().union(
        *(sets[other] for other in METHODS if other != method)
    )) for method in METHODS}
    shared = {method: len(sets[method]) - len(exclusive[method]) for method in METHODS}
    pairwise = {}
    for left, right in combinations(METHODS, 2):
        union = sets[left] | sets[right]
        pairwise[f"{left}__{right}"] = {
            "intersection": len(sets[left] & sets[right]),
            "union": len(union),
            "jaccard": len(sets[left] & sets[right]) / len(union) if union else None,
            "rescued_right_vs_left": len(sets[right] - sets[left]),
            "regressed_right_vs_left": len(sets[left] - sets[right]),
        }
    overlap = {
        "unit": "benchmark_id × mutant_id × seed (held-out only)",
        "kill_counts": {method: len(values) for method, values in sets.items()},
        "unique_kills_exclusive_across_all_methods": {
            method: len(values) for method, values in exclusive.items()
        },
        "shared_kills": shared,
        "pairwise": pairwise,
        "loop_a_subset_of_llm_only": sets["loop_a"].issubset(sets["llm_only"]),
        "loop_a_not_in_llm_only": sorted(sets["loop_a"] - sets["llm_only"]),
        "llm_only_not_in_loop_a": sorted(sets["llm_only"] - sets["loop_a"]),
        "guidance_included": False,
    }
    dump(output / "kill_overlap.json", overlap)

    llm_not_loop_a = sets["llm_only"] - sets["loop_a"]
    unique_rows = []
    for benchmark, seed, mutant_id in sorted(llm_not_loop_a):
        mutant = metadata[(benchmark, mutant_id)]
        unique_rows.append({
            "benchmark_id": benchmark, "seed": seed, "mutant_id": mutant_id,
            "exclusive_across_all_methods": (benchmark, seed, mutant_id) in set(exclusive["llm_only"]),
            "operator": mutant["operator"], "source_location": mutant["ast_span"],
            "mapped_decision": mutant["decision_id"], "mapped_condition": mutant["condition_id"],
            "original_predicate": mutant["original_predicate"],
            "mutated_predicate": mutant["mutated_predicate"],
            "killing_input_values": None,
            "execution_path": None,
            "observable_original_output": None,
            "observable_mutant_output": None,
            "evidence_status": "KILL_ID_RECORDED_BUT_KILLING_TEST_AND_TRACE_NOT_PERSISTED",
        })
    unique_analysis = {
        "definition": "LLM-only killed and Loop A did not kill, held-out only",
        "count": len(unique_rows), "rows": unique_rows,
        "recoverable_fields": ["operator", "source_location", "mapped_decision",
                               "mapped_condition", "predicate"],
        "unrecoverable_without_rerun": ["input_values", "execution_path", "observable_outputs"],
    }
    dump(output / "unique_kill_analysis.json", unique_analysis)

    diversity = {}
    for method in METHODS:
        method_rows = [row for row in rows if row["method"] == method]
        sizes = [int(row["suite_size"]) for row in method_rows]
        executions = [int(row["candidate_executions"]) for row in method_rows]
        coverages = [float(row["mcdc_coverage"]) for row in method_rows]
        diversity[method] = {
            "runs": len(method_rows),
            "suite_size": {"mean": statistics.mean(sizes), "min": min(sizes), "max": max(sizes),
                           "total": sum(sizes)},
            "generation_execution_budget_used": {
                "mean_candidate_executions": statistics.mean(executions),
                "total_candidate_executions": sum(executions),
                "frozen_max_additional_candidate_budget_applies_only_to_boundary_and_loop_b": True,
            },
            "unique_suite_hashes": len({row["suite_hash"] for row in method_rows}),
            "input_diversity": {"status": "NOT_EVALUABLE", "reason": "suite inputs were not persisted"},
            "boundary_distance": {"status": "NOT_EVALUABLE", "reason": "suite inputs were not persisted"},
            "path_diversity": {
                "status": "STRUCTURAL_PROXY_ONLY", "proxy": "observed directional MC/DC",
                "mean_mcdc_coverage": statistics.mean(coverages),
                "reason": "per-test execution paths were not persisted",
            },
            "output_diversity": {"status": "NOT_EVALUABLE", "reason": "per-test outputs were not persisted"},
        }
    dump(output / "suite_diversity_analysis.json", {
        "methods": diversity,
        "runtime_note": "Loop A, Boundary, and Loop B share one Loop-A generation run; repeated runtime values are not additive method runtimes.",
        "comparability_note": "LLM-only used historical iteration counts; Boundary and Loop B shared max additional-test/candidate budgets.",
    })

    discard = {
        "question": "Did Loop A generate but reject tests that LLM-only retained because they added no MC/DC obligation?",
        "status": "INSUFFICIENT_EVIDENCE",
        "answer": None,
        "reason": (
            "The frozen outputs retain Loop A aggregate candidate counts and accepted-suite hashes, "
            "but not Loop A rejected candidate inputs, rejection reasons, or candidate-to-suite identities."
        ),
        "available_evidence": {
            "loop_a_candidate_counts": True, "loop_a_suite_hashes": True,
            "loop_a_rejected_inputs": False, "loop_a_rejection_reasons": False,
            "llm_only_suite_inputs": False,
        },
        "rerun_performed": False,
    }
    dump(output / "loop_a_discard_analysis.json", discard)

    verdict = "D. 現有證據不足以判定"
    lines = [
        "# Held-out mutant kill overlap與測試多樣性分析", "",
        "本分析只讀既有`loop_b_v2_retrospective_rebuild`結果；沒有修改Loop B、增加operator或重跑實驗。Guidance kills未納入kill matrix。", "",
        "## Kill overlap", "",
        f"以`benchmark_id × mutant_id × seed`為單位共有{len(matrix)}個held-out observations。"
        f"LLM-only殺死{len(sets['llm_only'])}個，Loop A、Boundary與Loop B v2各殺死"
        f"{len(sets['loop_a'])}、{len(sets['loop_a_boundary'])}、{len(sets['loop_a_loop_b_v2'])}個。", "",
        f"Loop A的6/21 **不是** LLM-only 12/21的子集合。Loop A有"
        f"{len(sets['loop_a'] - sets['llm_only'])}個LLM-only未殺死的observations；LLM-only則有"
        f"{len(sets['llm_only'] - sets['loop_a'])}個Loop A未殺死的observations。", "",
        "| Pair | Intersection | Union | Jaccard | Right rescued | Right regressed |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, item in pairwise.items():
        lines.append(f"| {name.replace('__', ' vs ')} | {item['intersection']} | {item['union']} | "
                     f"{item['jaccard']:.3f} | {item['rescued_right_vs_left']} | {item['regressed_right_vs_left']} |")
    lines += ["", "## LLM-only unique kills", "",
              f"LLM-only相對Loop A多出{len(llm_not_loop_a)}個held-out observations。Operator、AST位置與decision/condition可由mutant manifest確認；"
              "但正式結果沒有保存LLM-only suite inputs、逐測試trace或Original/Mutant outputs，因此不能判定是哪一個輸入與路徑造成kill。", "",
              "## Suite與預算", "",
              "| Method | Mean suite size | Candidate executions | Unique suite hashes | Mean MC/DC |",
              "|---|---:|---:|---:|---:|"]
    for method in METHODS:
        item = diversity[method]
        lines.append(f"| {method} | {item['suite_size']['mean']:.2f} | "
                     f"{item['generation_execution_budget_used']['total_candidate_executions']} | "
                     f"{item['unique_suite_hashes']} | {item['path_diversity']['mean_mcdc_coverage']:.1%} |")
    lines += ["", "實際輸入多樣性、boundary distance、完整path diversity與output diversity無法由suite hash和aggregate coverage還原。"
              "此外，LLM-only使用原benchmark iteration counts，而Boundary與Loop B只共享追加預算，因此suite size與總生成預算並不公平。", "",
              "## Loop A discard問題", "",
              "現有輸出沒有保存Loop A被拒絕的candidate inputs與rejection reasons，也沒有保存LLM-only的suite inputs，"
              "因此無法確認Loop A是否曾生成同一批有效測試、又因沒有增加MC/DC obligation而捨棄。", "",
              "## 最終判定", "", f"**{verdict}**", "",
              "目前同時存在兩種合理解釋：LLM-only suite較大且總候選預算較高，或其輸入／行為較多樣；"
              "但缺少suite內容、boundary distance、trace與outputs，無法在A與B之間作出證據充分的選擇。"
              "所有held-out mutants又都屬同一`numeric_boundary_witness` operator，亦不足以支持C。", ""]
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8")

    after = verify_checksums(results)
    dump(output / "source_integrity.json", {
        "before": before, "after": after,
        "all_unchanged": all(before.values()) and all(after.values()),
    })


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--experiment-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    main(args.results, args.experiment_root, args.output)
