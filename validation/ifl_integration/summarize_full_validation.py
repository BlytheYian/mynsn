"""Summarize completed validation artifacts without rerunning experiments."""
from __future__ import annotations

import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
ARTIFACTS = HERE / "artifacts"
OUT = ARTIFACTS / "full_validation"


def load(name: str) -> dict:
    return json.loads((ARTIFACTS / name / "report.json").read_text(encoding="utf-8"))


def main() -> None:
    integration = load("")
    loop_b = load("loop_b")
    bugs = load("real_bugs")
    projects = load("full_projects")
    comparisons = load("heldout_comparisons")
    tqdm4 = load("tqdm4_replay")
    methods = bugs["summary"]["methods"]
    summary = {
        "protocol": {
            "synthetic_runs": integration["completed"],
            "synthetic_unsupported": integration["unsupported"],
            "synthetic_replay_cases": integration["replay"]["cases"],
            "real_bug_runs": len(bugs["statuses"]),
            "real_bug_replay_cases": bugs["replay"]["cases"],
            "full_project_cases": projects["total"],
            "fixed_first_pairs": comparisons["pairs"],
            "additional_historical_replays": 1,
        },
        "loop_b_control": loop_b["result"],
        "real_bug_methods": methods,
        "full_project_replay": {"discriminating": projects["discriminating"], "total": projects["total"]},
        "fixed_first_comparison": comparisons["methods"],
        "tqdm4_replay": {"discriminates": tqdm4["discriminates"], "scope": tqdm4["scope"]},
        "conclusion": (
            "The system executes end to end, preserves replay evidence, and reveals selected historical defects. "
            "The present corpus does not establish that IFL outperforms random or boundary baselines."
        ),
        "limits": [
            "The output-boundary Loop B has one controlled held-out-mutant result, not a cross-project effectiveness corpus.",
            "BugsInPy slices and the Tqdm-4 replay are retrospective because their inputs were designed after patches were known.",
            "The fixed-first full-project pairs are simple: IFL, random, and boundary detect all six seeded runs.",
        ],
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# IFL full validation summary", "", "## Completed runs", "",
        f"- Production synthetic integration: {integration['completed']} runs, {integration['unsupported']} unsupported, and {integration['replay']['cases']} replay cases.",
        f"- Loop B mechanism control: baseline {loop_b['result']['baseline_size']} to enhanced {loop_b['result']['enhanced_size']}; held-out mutants {loop_b['result']['heldout_killed']}/{loop_b['result']['heldout_total']}.",
        f"- BugsInPy control-logic slices: {len(bugs['statuses'])} runs and {bugs['replay']['cases']} replay cases, all passed.",
        f"- Existing full-project fixed/buggy replay: {projects['discriminating']}/{projects['total']} cases discriminate.",
        f"- Added Tqdm-4 historical full-project replay: {'discriminates' if tqdm4['discriminates'] else 'does not discriminate'}.",
        "", "## BugsInPy slice results", "",
        "| Method | Baseline to enhanced runs | Unique defects | Candidate attempts | Added tests |",
        "| --- | --- | --- | --- | --- |",
    ]
    for name, row in methods.items():
        lines.append(
            f"| {name} | {row['baseline']} to {row['enhanced']} / 21 | "
            f"{row['baseline_unique']} to {row['enhanced_unique']} / 7 | {row['attempts']} | {row['additions']} |"
        )
    lines += ["", "## Fixed-first full-project comparison", "", "| Method | Detected runs | Total runs |", "| --- | --- | --- |"]
    for name, row in comparisons["methods"].items():
        lines.append(f"| {name} | {row['detected_runs']} | {row['runs']} |")
    lines += [
        "", "## Interpretation", "", summary["conclusion"], "",
        "The 1/1 Loop B result is a controlled mechanism check. The Tqdm-4 replay confirms that a real historical defect is observable on untouched project commits, but it was constructed from a known patch. Neither result is evidence of comparative superiority.",
        "", "## Limits", "", *[f"- {limit}" for limit in summary["limits"]], "",
    ]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"synthetic": integration["completed"], "real_bug_runs": len(bugs["statuses"]), "tqdm4": tqdm4["discriminates"]}))


if __name__ == "__main__":
    main()
