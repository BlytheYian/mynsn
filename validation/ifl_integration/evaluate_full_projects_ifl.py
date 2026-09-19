"""Record fixed/buggy full-project scenarios executed through IFL's runtime hook."""
import json
from pathlib import Path

from test_full_project_scenarios import CASES, run

OUT = Path(__file__).resolve().parent / "artifacts" / "full_projects_ifl"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    for case in CASES:
        fixed, buggy = run(case, "fixed"), run(case, "buggy")
        rows.append({"case": case[0], "fixed": fixed, "buggy": buggy,
                     "discriminates": fixed["status"] == "return" and buggy["status"] == "exception"})
    report = {"cases": rows, "discriminating": sum(row["discriminates"] for row in rows), "total": len(rows),
              "interpretation": "known BugsInPy cases used for runtime regression, not held-out effectiveness evaluation"}
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = ["# IFL 完整專案情境回歸", "",
             "每個 case 透過 IFL runtime scenario hook 載入插樁後的完整原始模組；fixed 必須通過，buggy 必須觸發例外。", "",
             "| Case | Fixed | Buggy | Discriminates |", "| --- | --- | --- | --- |"]
    for row in rows:
        lines.append(f"| {row['case']} | {row['fixed']['status']} | {row['buggy']['status']} | {'yes' if row['discriminates'] else 'no'} |")
    lines += ["", "這是執行期整合與回歸證據。四個案例先前已被用於設計 adapter，不能作為未見錯誤揭露能力的估計。"]
    (OUT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert report["discriminating"] == report["total"], report
    print(json.dumps({"discriminating": report["discriminating"], "total": report["total"]}))


if __name__ == "__main__":
    main()
