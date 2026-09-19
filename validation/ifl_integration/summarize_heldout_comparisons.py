"""Aggregate fixed-first full-project candidate-generation comparisons."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "artifacts" / "heldout_comparisons"
SOURCES = [
    HERE / "artifacts" / "heldout_tqdm2" / "report.json",
    HERE / "artifacts" / "heldout_luigi32" / "report.json",
]


def main():
    reports = [json.loads(path.read_text(encoding="utf-8")) for path in SOURCES]
    methods = reports[0]["protocol"]["methods"]
    summary = {
        method: {
            "detected_runs": sum(report["summary"][method]["detected"] for report in reports),
            "runs": sum(report["summary"][method]["runs"] for report in reports),
        }
        for method in methods
    }
    result = {
        "pairs": [report["protocol"]["pair"] for report in reports],
        "methods": summary,
        "interpretation": (
            "All methods detected both simple held-out pairs in every seed. "
            "This supports runtime replay, but shows no IFL advantage over random or boundary selection."
        ),
        "scope_limit": (
            "Production IFL currently has no mutation registry, guidance-mutant loop, RIPR diagnosis, "
            "or enhancement acceptance gate. These are candidate-generation comparisons, not evidence "
            "for mutation-guided IFL compensation."
        ),
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = ["# Fixed-first 完整專案候選比較", "",
             "兩個 pair 均先以 fixed commit 生成並凍結套件，再首次執行 buggy commit。", "",
             "| Method | Detected runs | Total runs |", "| --- | --- | --- |"]
    for method, row in summary.items():
        lines.append(f"| {method} | {row['detected_runs']} | {row['runs']} |")
    lines += ["", result["interpretation"], "", "## Scope limit", "", result["scope_limit"]]
    (OUT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(result["methods"]))


if __name__ == "__main__":
    main()
