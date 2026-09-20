"""Post-process a completed retrospective reconstruction without rerunning it."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def main(root: Path) -> None:
    per_benchmark = load(root / "per_benchmark.json")
    funnel = load(root / "candidate_funnel.json")
    operator = load(root / "operator_analysis.json")
    aggregate = load(root / "aggregate.json")
    methods = ("llm_only", "loop_a", "loop_a_boundary", "loop_a_loop_b_v2")
    totals = {}
    for method in methods:
        rows = [item["methods"][method] for item in per_benchmark]
        totals[method] = {
            "macro_mean_mcdc_coverage": sum(row["mean_mcdc_coverage"] for row in rows) / len(rows),
            "heldout_kills": sum(row["heldout_kills_total_across_seeds"] for row in rows),
            "heldout_total": sum(row["heldout_total_across_seeds"] for row in rows),
            "heldout_mutation_score": (
                sum(row["heldout_kills_total_across_seeds"] for row in rows)
                / sum(row["heldout_total_across_seeds"] for row in rows)
            ),
            "candidate_executions": sum(row["candidate_executions"] for row in rows),
        }
    funnel_totals = {
        key: sum(int(row[key]) for row in funnel)
        for key in (
            "total_valid_mutants", "baseline_killed", "baseline_survivors",
            "supported_mapped_survivors", "planner_invocations", "candidates_generated",
            "domain_valid", "fixed_pass", "nonduplicate", "mutant_sensitive",
            "output_different", "assertion_created", "guidance_mutants_killed",
            "accepted_tests",
        )
    }
    funnel_totals["suite_hash_changed_runs"] = sum(row["suite_hash_changed"] for row in funnel)
    funnel_totals["runs"] = len(funnel)
    stop_reasons = Counter(str(row["stopping_reason"] or "COMPLETED") for row in funnel)
    increment = totals["loop_a_loop_b_v2"]["heldout_kills"] - totals["loop_a"]["heldout_kills"]
    aggregate.update({
        "method_totals": totals,
        "loop_b_candidate_funnel": funnel_totals,
        "loop_b_stop_reasons": dict(stop_reasons),
        "heldout_incremental_kills": increment,
        "accepted_tests_per_additional_heldout_kill": (
            funnel_totals["accepted_tests"] / increment if increment > 0 else None
        ),
        "heldout_applicable_benchmarks": 4,
        "heldout_not_applicable_benchmarks": ["surgery_risk", "icu_admission"],
        "analysis_note": "seed totals are repeated runs within six benchmarks, not independent bugs",
    })
    (root / "aggregate.json").write_text(
        json.dumps(aggregate, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    rows = []
    for item in per_benchmark:
        data = item["methods"]
        rows.append(
            f"| {item['benchmark_id']} | {data['llm_only']['mean_mcdc_coverage']:.1%} | "
            f"{data['loop_a']['mean_mcdc_coverage']:.1%} | "
            f"{data['loop_a']['heldout_kills_total_across_seeds']}/{data['loop_a']['heldout_total_across_seeds']} | "
            f"{data['loop_a_boundary']['heldout_kills_total_across_seeds']}/{data['loop_a_boundary']['heldout_total_across_seeds']} | "
            f"{data['loop_a_loop_b_v2']['heldout_kills_total_across_seeds']}/{data['loop_a_loop_b_v2']['heldout_total_across_seeds']} | "
            f"{data['heldout_incremental_kills_loop_b_minus_loop_a']:+d} |"
        )
    report = "\n".join([
        "# Loop B v2 六基準重建實驗結果", "",
        "本次使用同一現行工具重新生成所有套件，屬於 development/retrospective contemporary reconstruction。"
        "它不是原論文結果復原，也不是新的外部驗證。每個 benchmark 的3個 seeds是重複生成，不能解讀成3個獨立錯誤。", "",
        "## 主要結果", "",
        "| Benchmark | LLM-only MC/DC | Loop A MC/DC | Loop A held-out | Boundary held-out | Loop B v2 held-out | Loop B增量 |",
        "|---|---:|---:|---:|---:|---:|---:|", *rows, "",
        f"跨可評估的21個 held-out seed-mutant observations，LLM-only為{totals['llm_only']['heldout_kills']}/21，"
        f"Loop A為{totals['loop_a']['heldout_kills']}/21，Boundary為{totals['loop_a_boundary']['heldout_kills']}/21，"
        f"Loop B v2為{totals['loop_a_loop_b_v2']['heldout_kills']}/21。Loop B相對Loop A的held-out增量為{increment}。", "",
        "`surgery_risk`與`icu_admission`在現行operator pool中各只有一個mutant，全部分配給Guidance，"
        "因此沒有held-out分母；其0/0不可解讀為零分。", "",
        "## Loop B候選漏斗", "",
        f"18個runs共觀察到{funnel_totals['baseline_survivors']}個Guidance survivors，"
        f"其中{funnel_totals['supported_mapped_survivors']}個可映射並觸發planner。Planner產生"
        f"{funnel_totals['candidates_generated']}個候選；{funnel_totals['domain_valid']}個通過domain，"
        f"{funnel_totals['fixed_pass']}個在Original正常return，{funnel_totals['nonduplicate']}個非重複，"
        f"{funnel_totals['mutant_sensitive']}個造成infection，{funnel_totals['output_different']}個傳播到輸出，"
        f"並全部建立{funnel_totals['assertion_created']}個Regression Assertions。最終接受"
        f"{funnel_totals['accepted_tests']}個新Test＋Oracle；{funnel_totals['suite_hash_changed_runs']}/18個runs的Enhanced Suite hash改變。", "",
        "這證明Loop B v2本身確實運作並增加Oracle-confirmed Guidance kills；本次沒有將這些改善轉移成額外held-out kills。", "",
        "## 九項研究問題", "",
        f"1. **Coverage–Mutation Gap：部分重現。** 現代重建中Loop A的跨benchmark MC/DC宏平均為"
        f"{totals['loop_a']['macro_mean_mcdc_coverage']:.1%}，但held-out score只有"
        f"{totals['loop_a']['heldout_mutation_score']:.1%}。舊論文的原數值因原始results未保存，不能逐值重現。",
        f"2. **Loop A留下survivors：是。** 候選漏斗共記錄{funnel_totals['baseline_survivors']}個Guidance survivor observations。",
        f"3. **Baseline直接殺死的operator：** 現行pool只有`numeric_boundary_witness`；Loop A直接殺死"
        f"{funnel_totals['baseline_killed']}個Guidance observations，不能進行跨operator排名。",
        f"4. **可觸發Loop B的survivors：** {funnel_totals['supported_mapped_survivors']}個，均屬可映射的數值邊界operator。",
        f"5. **增加Oracle-confirmed tests：是。** 共接受{funnel_totals['accepted_tests']}個Regression Assertion tests。",
        f"6. **增加Guidance kills：是。** 共新增{funnel_totals['guidance_mutants_killed']}個seed-level Guidance kills。",
        f"7. **增加Held-out kills：否。** Loop A與Loop B v2均為{totals['loop_a']['heldout_kills']}/21，增量0。",
        f"8. **相較Boundary是否有額外held-out價值：沒有。** Boundary與Loop B v2也同為"
        f"{totals['loop_a_boundary']['heldout_kills']}/21；Loop B的價值只在本次Guidance定向補強證據。",
        "9. **成本／新增kill：** Loop B使用"
        f"{totals['loop_a_loop_b_v2']['candidate_executions']}次候選評估並接受{funnel_totals['accepted_tests']}個測試，"
        "但新增held-out kill為0，因此accepted tests per additional held-out kill不定義，不能報成有限成本。", "",
        "## 解讀", "",
        "本次結果支持較窄的結論：Loop B v2能針對已知Guidance survivors生成可重播的Regression Tests，"
        "但在這六個回溯基準與目前split下沒有顯示held-out泛化。LLM-only雖然MC/DC較低，held-out kills反而較高，"
        "進一步顯示結構覆蓋與此mutation pool的錯誤區分能力並非單調對應。", "",
        f"Stop reasons：`{json.dumps(dict(stop_reasons), ensure_ascii=False, sort_keys=True)}`。", "",
        "## Operator範圍限制", "",
        f"本次held-out operator分析只有：`{', '.join(operator)}`。因此無法回答哪一種不同operator最適合Loop B；"
        "結論僅適用於現行數值邊界mutants。", "",
    ])
    (root / "report.md").write_text(report, encoding="utf-8")
    checksum_names = (
        "per_seed.csv", "per_benchmark.json", "candidate_funnel.json",
        "heldout_comparison.json", "operator_analysis.json", "aggregate.json", "report.md",
    )
    checksums = {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                 for name in checksum_names}
    (root / "result_checksums.sha256.json").write_text(
        json.dumps(checksums, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    main(parser.parse_args().root)
