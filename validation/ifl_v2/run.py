"""Run contracts, freeze baselines/suites, then evaluate untouched held-out.

python -B validation/ifl_v2/run.py
No package installation, network, paid API, or production source edits.
"""
from __future__ import annotations

import io
import json
import platform
import statistics
import subprocess
import sys
import time
import unittest
from pathlib import Path

from checks import Contracts, production_reproductions
from corpus import SUBJECTS
from engine import (ROOT, analyze, augment, diagnose, digest, domain_verdict, execute, input_domain,
                    killed, mutants, pure_eval, structural_suite, valid_observation)

HERE = Path(__file__).resolve().parent
OUT = HERE / "artifacts"
SEEDS = [7, 19, 43]
METHODS = ["random", "boundary", "targeted"]
BUDGET = 8
ADDITIONS = 3


def save(name, data):
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def production_hashes():
    import hashlib
    paths = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    # Spec and new validation assets are intentionally outside the protected set.
    return {raw.decode("utf-8"): hashlib.sha256((ROOT / raw.decode("utf-8")).read_bytes()).hexdigest()
            for raw in paths.split(b"\0") if raw and not raw.decode("utf-8").startswith("validation/")
            and raw.decode("utf-8") != "IFL-Test-Graduation-Project-Work-Spec.md"}


def verify_pair(rows, pair, decisions):
    """Re-evaluate the evidence; do not consume a generator success flag."""
    ia, ea = pair["a"]
    ib, eb = pair["b"]
    assert ia != ib
    a, b = rows[ia]["events"][ea], rows[ib]["events"][eb]
    assert a["decision"] == b["decision"]
    decision = next(d for d in decisions if d.node_id == a["decision"])
    va = [bool(pure_eval(c.expression, a["values"])) for c in decision.condition_set.conditions]
    vb = [bool(pure_eval(c.expression, b["values"])) for c in decision.condition_set.conditions]
    assert va == a["vector"] and vb == b["vector"]
    assert [i for i, (x, y) in enumerate(zip(va, vb)) if x != y] == [pair["index"]]
    da = bool(pure_eval(decision.expression_str, a["values"]))
    db = bool(pure_eval(decision.expression_str, b["values"]))
    assert da == a["result"] and db == b["result"] and da != db


def main():
    start = time.monotonic()
    OUT.mkdir(parents=True, exist_ok=True)
    before = production_hashes()
    contract_stream = io.StringIO()
    contract_result = unittest.TextTestRunner(stream=contract_stream, verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(Contracts))
    (OUT / "contracts.txt").write_text(contract_stream.getvalue(), encoding="utf-8")
    if not contract_result.wasSuccessful():
        raise RuntimeError(contract_stream.getvalue())

    prepared = []
    for subject in SUBJECTS:
        ds = analyze(subject["source"])
        prepared.append(dict(subject=subject, decisions=ds, domain=input_domain(subject),
                             mutants=mutants(subject["source"], ds)))
    manifest = dict(protocol="2.1", corpus_hash=digest(SUBJECTS), seeds=SEEDS, methods=METHODS,
                    candidate_budget=BUDGET, added_test_budget=ADDITIONS,
                    oracle="typed JSON return or explicitly declared exception; characterization only",
                    operators="comparison boundary/complement, and-or, atomic-name negation",
                    split="SHA256-sorted AST locations; every third held-out if multiple locations",
                    python=sys.version, platform=platform.platform(),
                    code_hashes={p.name: digest(p.read_text(encoding="utf-8")) for p in HERE.glob("*.py")},
                    subjects=[dict(name=p["subject"]["name"], source_hash=digest(p["subject"]["source"]),
                                   domains=p["subject"]["domains"],
                                   mutants=[{k: v for k, v in m.items() if k != "source"} for m in p["mutants"]])
                              for p in prepared])
    save("manifest.json", manifest)  # fixed before the first subject execution
    manifest_hash = digest(manifest)
    baselines, frozen, trace_evidence = [], [], []
    pair_checks = 0

    # Generation phase receives guidance only. No held-out execution in this phase.
    for p in prepared:
        s, ds, domain = p["subject"], p["decisions"], p["domain"]
        print(f"Generate: {s['name']} ({len(domain)} inputs)", flush=True)
        rows = [execute(s["source"], inputs, ds) for inputs in domain]
        assert all(valid_observation(row["observation"], s["exceptions"]) for row in rows)
        p["originals"] = rows
        guidance = [m for m in p["mutants"] if m["split"] == "guidance"]
        trace_evidence.append(dict(subject=s["name"], inputs=domain, executions=rows))
        for seed in SEEDS:
            suite, pairs, uncovered = structural_suite(rows, ds, seed)
            # Full-domain original observations are used only for structural matching.
            v0 = dict(subject=s["name"], seed=seed, suite=suite, pairs=pairs, uncovered=uncovered,
                      source_hash=digest(s["source"]), domain_hash=digest(domain),
                      oracle_hash=digest(manifest["oracle"]))
            v0["frozen_hash"] = digest(v0)
            baselines.append(v0)
            # Materialize each immutable V0 before any method is given its copy.
            save("baselines.json", baselines)
            for pair in pairs:
                # Fresh executions recheck the recorded invocation and its truth values.
                replayed = list(rows)
                for index in {pair["a"][0], pair["b"][0]}:
                    replayed[index] = execute(s["source"], domain[index], ds)
                    assert replayed[index] == rows[index]
                verify_pair(replayed, pair, ds)
                pair_checks += 1
            for method in METHODS:
                result = augment(s, domain, rows, list(suite), guidance, method, seed, BUDGET, ADDITIONS)
                result.update(subject=s["name"], v0_hash=v0["frozen_hash"],
                              oracle_hash=v0["oracle_hash"], source_hash=v0["source_hash"])
                assert set(suite).issubset(result["suite"])
                assert set(result["accepted"]).issubset(q["input_index"] for q in result["queries"] if q["killed"])
                result["frozen_hash"] = digest({k: result[k] for k in
                                               ("suite", "v0_hash", "oracle_hash", "source_hash", "method", "seed")})
                frozen.append(result)
    save("frozen_suites.json", frozen)
    save("trace_evidence.json", trace_evidence)
    freeze_hash = digest(frozen)
    print("All suites frozen; now evaluating held-out and finite-domain answers.", flush=True)

    # Evaluation phase: exhaustive answers never feed generation or stopping.
    audits, outcomes, replay_cases, replay_sources = [], [], [], {}
    exhaustive_executions = 0
    for p in prepared:
        s, domain, rows = p["subject"], p["domain"], p["originals"]
        runs = [r for r in frozen if r["subject"] == s["name"]]
        selected = sorted({i for r in runs for i in r["suite"]})
        original_id = s["name"] + ":original"
        replay_sources[original_id] = s["source"]
        for i in selected:
            replay_cases.append(dict(id=f"{original_id}:{i}", source=original_id,
                                     inputs=domain[i], expected=rows[i]["observation"]))
        mutation_tables, classifications = {}, {}
        for m in p["mutants"]:
            results = [execute(m["source"], inputs) for inputs in domain]
            exhaustive_executions += len(domain)
            witnesses = [i for i, result in enumerate(results) if killed(rows[i], result, s["exceptions"])]
            errors = [i for i, result in enumerate(results)
                      if not valid_observation(result["observation"], s["exceptions"])]
            classification = domain_verdict(rows, results, s["exceptions"])
            mutation_tables[m["id"]] = results
            classifications[m["id"]] = classification
            audit = dict(subject=s["name"], mutant=m["id"], split=m["split"], site=m["site"],
                         classification=classification, witnesses=witnesses, execution_errors=errors,
                         comparisons=len(domain), observation_hash=digest([r["observation"] for r in results]))
            audits.append(audit)
            source_id = s["name"] + ":" + m["id"]
            replay_sources[source_id] = m["source"]
            for i in selected:
                replay_cases.append(dict(id=f"{source_id}:{i}", source=source_id,
                                         inputs=domain[i], expected=results[i]["observation"]))
        for run in runs:
            v0 = next(b for b in baselines if b["frozen_hash"] == run["v0_hash"])
            for query in run["queries"]:
                for mid in query["killed"]:
                    assert next(m for m in p["mutants"] if m["id"] == mid)["split"] == "guidance"
                    i = query["input_index"]
                    assert killed(rows[i], mutation_tables[mid][i], s["exceptions"]), "Invalid claimed kill"
            evidence = []
            for m in p["mutants"]:
                results = mutation_tables[m["id"]]
                before_kills = [i for i in v0["suite"] if killed(rows[i], results[i], s["exceptions"])]
                after_kills = [i for i in run["suite"] if killed(rows[i], results[i], s["exceptions"])]
                runtime_errors = [i for i in run["suite"] if not valid_observation(results[i]["observation"], s["exceptions"])]
                detail = dict(mutant=m["id"], split=m["split"], classification=classifications[m["id"]],
                              before=bool(before_kills), after=bool(after_kills),
                              kill_witnesses=after_kills, execution_errors=runtime_errors)
                if after_kills and not before_kills:
                    i = after_kills[0]
                    detail["ripr"] = diagnose(s, m, domain[i], rows[i])
                evidence.append(detail)
            outcomes.append(dict(subject=s["name"], seed=run["seed"], method=run["method"],
                                 baseline_size=len(v0["suite"]), final_size=len(run["suite"]),
                                 attempts=len(run["queries"]), stop=run["stop"],
                                 pairs=len(v0["pairs"]), uncovered=v0["uncovered"],
                                 mutation_evaluations=run["mutation_evaluations"], evidence=evidence))

    assert digest(frozen) == freeze_hash
    save("finite_domain_audit.json", audits)
    save("replay_request.json", dict(sources=replay_sources, cases=replay_cases))
    replay_process = subprocess.run([sys.executable, "-B", str(HERE / "replay.py"),
                                     str(OUT / "replay_request.json")],
                                    capture_output=True, text=True, timeout=60)
    if replay_process.returncode != 0:
        raise RuntimeError(replay_process.stdout + replay_process.stderr)
    replay_result = json.loads(replay_process.stdout)
    production = production_reproductions()
    after = production_hashes()
    unchanged = before == after
    assert unchanged, "Protected source hash changed"
    save("protected_sources.json", dict(before=before, after=after, unchanged=unchanged))

    aggregates = []
    for method in METHODS:
        for seed in SEEDS:
            sample = [o for o in outcomes if o["method"] == method and o["seed"] == seed]
            row = dict(method=method, seed=seed, subjects=len(sample),
                       attempts=sum(o["attempts"] for o in sample),
                       added=sum(o["final_size"] - o["baseline_size"] for o in sample))
            for split in ("guidance", "heldout"):
                evidence = [e for o in sample for e in o["evidence"] if e["split"] == split]
                row[split] = dict(before=sum(e["before"] for e in evidence),
                                  after=sum(e["after"] for e in evidence),
                                  non_equivalent=sum(e["classification"] == "non-equivalent" for e in evidence),
                                  total=len(evidence))
            aggregates.append(row)

    report = dict(protocol="2.1", manifest_hash=manifest_hash, frozen_suites_hash=freeze_hash,
                  corpus_subjects=len(prepared), finite_inputs=sum(len(p["domain"]) for p in prepared),
                  contract_tests=contract_result.testsRun, contract_passed=contract_result.wasSuccessful(),
                  pair_replays=pair_checks, replay=replay_result, protected_files=len(before),
                  production_sources_unchanged=unchanged, production_reproductions=production,
                  generated_mutants=len(audits),
                  finite_domain_equivalent=sum(a["classification"] == "equivalent-in-domain" for a in audits),
                  unresolved_mutants=sum(a["classification"] == "unresolved" for a in audits),
                  original_enumeration_executions=sum(len(p["domain"]) for p in prepared),
                  mutation_audit_executions=exhaustive_executions,
                  search_mutation_executions=sum(o["mutation_evaluations"] for o in outcomes),
                  aggregates=aggregates, outcomes=outcomes, elapsed_seconds=round(time.monotonic()-start, 3))
    save("report.json", report)
    write_report(report, prepared, audits)
    (OUT / "test_frozen_replay.py").write_text(
        '"""Generated pytest-compatible replay; also executable with Python alone."""\n'
        'import sys\nfrom pathlib import Path\n'
        'sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
        'from replay import validate\n\n'
        'def test_frozen_observations():\n'
        '    result = validate(Path(__file__).with_name("replay_request.json"))\n'
        '    assert result["passed"], result["failures"]\n\n'
        'if __name__ == "__main__":\n'
        '    test_frozen_observations()\n'
        '    print("Frozen replay assertions passed")\n', encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("corpus_subjects", "finite_inputs", "contract_tests",
                                          "pair_replays", "replay", "generated_mutants",
                                          "production_sources_unchanged", "elapsed_seconds")}))


def write_report(r, prepared, audits):
    lines = ["# IFL-Test 2.1 獨立原型驗證報告", "", "日期：2026-09-19。所有數值由 run.py 產生。", "",
             "本輪驗證通用有限域原型與規格判定，未接入生產 IFL 雙迴圈、SMT、LLM、API 或 UI。",
             "原型使用既有 ASTParser；候選排序、執行觀察、pair 驗證及 mutant 評估為獨立驗證程式。", "",
             f"- 固定語料：{r['corpus_subjects']} 類合成函式、{r['finite_inputs']} 個完整列舉輸入。",
             f"- 控制檢查：{r['contract_tests']} 項通過；pair 新執行重驗 {r['pair_replays']} 組。",
             f"- 凍結套件原／变異程式的獨立程序重播：{r['replay']['cases']} 次，失敗 {len(r['replay']['failures'])} 次。",
             f"- Mutants：{r['generated_mutants']} 個；域內等價 {r['finite_domain_equivalent']}、未決 {r['unresolved_mutants']}。",
             f"- {r['protected_files']} 個既有 tracked 檔案 SHA-256 前後一致：{r['production_sources_unchanged']}。", "",
             "## 實驗邊界與公平性", "",
             "先依 AST 位置分割 guidance／held-out，再凍結各 seed 的 V0；各方法只取得 guidance，全部套件凍結後才執行 held-out。",
             "Random、Boundary、Targeted 共用 mutation kill 接受規則，只比較候選排序；Random 不是無回饋純隨機套件基準。",
             "每函式／每 seed 上限 8 個新候選、3 個接受測試；方法可提早停止。另列實際 mutant 執行數，不主張等時間或速度優勢。",
             "V0 以原程式全域列舉結果配對，並非既有 IFL 生成器。有限域答案只在最終評估生成，不供候選策略查詢。",
             "Oracle 是固定 typed-output characterization；例外只有語料預先宣告類型可作觀察，其他執行錯誤／step-limit 不算 kill。",
             "Trace 只記錄 decision 行的局部狀態，邏輯值另於純表達式快照推導；並非實際條件探針或認證 MC/DC。",
             "相同函式的 held-out 不是跨專案資料；位置群組隔離也不保證巢狀 mutants 語意獨立。", "",
             "## 方法比較", "", "以下是每個 seed 在全部函式上的 kill 數平均；分母為域內有有效區分輸入的 mutants。", "",
             "| 方法 | Guidance 基線 → 補強 | Held-out 基線 → 補強 | Held-out 新增範圍（3 seeds） | 平均新增測試 | 平均候選 |",
             "| --- | --- | --- | --- | --- | --- |"]
    for method in METHODS:
        rows = [a for a in r["aggregates"] if a["method"] == method]
        mean = lambda fn: statistics.mean(fn(a) for a in rows)
        g, h = rows[0]["guidance"]["non_equivalent"], rows[0]["heldout"]["non_equivalent"]
        deltas = [a["heldout"]["after"]-a["heldout"]["before"] for a in rows]
        lines.append(f"| {method} | {mean(lambda a:a['guidance']['before']):.2f} → {mean(lambda a:a['guidance']['after']):.2f} / {g} | "
                     f"{mean(lambda a:a['heldout']['before']):.2f} → {mean(lambda a:a['heldout']['after']):.2f} / {h} | "
                     f"{min(deltas)}–{max(deltas)} | {mean(lambda a:a['added']):.2f} | {mean(lambda a:a['attempts']):.2f} |")
    deltas = [a["heldout"]["after"] - a["heldout"]["before"] for a in r["aggregates"]]
    lines += ["", "逐 seed 數值及逐 mutant 證據保存在 report.json；未做顯著性檢定。", ""]
    if max(deltas) == 0:
        lines += ["**本輪三種策略的 held-out 新增揭露均為 0。可以確認 guidance 補強與證據重播流程，不能據此宣稱對未見錯誤有新增揭露能力。**", ""]
    lines += [
              "## 逐函式結果", "", "此表列 targeted，seed=7；完整 3 seeds × 3 方法全部保存，沒有排除失敗或無提升函式。", "",
              "| 函式 | 輸入數 | 有效 pair／條件 | Guidance kill 前→後 | Held-out kill 前→後 | 停止原因 |",
              "| --- | --- | --- | --- | --- | --- |"]
    for p in prepared:
        o = next(o for o in r["outcomes"] if o["subject"] == p["subject"]["name"] and o["method"] == "targeted" and o["seed"] == 7)
        counts = []
        for split in ("guidance", "heldout"):
            es = [e for e in o["evidence"] if e["split"] == split]
            counts.append(f"{sum(e['before'] for e in es)}→{sum(e['after'] for e in es)} / {sum(e['classification']=='non-equivalent' for e in es)}")
        lines.append(f"| {o['subject']} | {len(p['domain'])} | {o['pairs']}/{sum(d.condition_set.k for d in p['decisions'])} | {counts[0]} | {counts[1]} | {o['stop']} |")
    lines += ["", "0 個 held-out 的函式不提供 held-out 成效證據。未完成 pair 保留 uncovered，不當成 infeasible。", "",
              "## 原始系統的唯讀回歸結果", "", "下列 FAIL 是原始實作的實測缺陷，不是已修復項目：", "",
              "| 檢查 | 預期 | 實際 | 結果 |", "| --- | --- | --- | --- |"]
    for finding in r["production_reproductions"]:
        lines.append(f"| {finding['name']} | `{json.dumps(finding['expected'])}` | `{json.dumps(finding['actual'])}` | {finding['status']} |")
    lines += ["", "## 成本與重現", "",
              f"原始結構列舉 {r['original_enumeration_executions']} 次；三方法／三 seeds guidance 搜尋 {r['search_mutation_executions']} 次 mutant 執行；"
              f"最終有限域 mutant 審核另需 {r['mutation_audit_executions']} 次。pair 重驗、RIPR 診斷、控制案例與重播額外計算，"
              "以上分類不是總成本加總；不以快取或窮舉答案聲稱生成器效率。", "",
              "執行：`python -B validation/ifl_v2/run.py`。重播：`python -B validation/ifl_v2/artifacts/test_frozen_replay.py`。",
              "pytest-compatible 檔案已提供，使用 Python 直接執行相同 assertions；本環境未安裝 pytest，不宣稱跑過 pytest runner。", "",
              f"Manifest hash：`{r['manifest_hash']}`。凍結套件 hash：`{r['frozen_suites_hash']}`。", "",
              "## 主張與仍缺少的證據", "",
              "| 主張 | 本輪證據 | 尚缺／判定 |", "| --- | --- | --- |",
              "| 判定規則與凍結套件可重播 | 控制案例、pair 重驗、獨立程序重播 | 本語料下成立；不代表全部 Python |",
              "| 多函式可自動分析與補強 | 12 類、共用引擎、無依函式名的生成特例 | 本原型範圍成立，缺真實專案 |",
              "| Targeted 優於 Random／Boundary | 同 V0／Oracle／候選上限比較 | 依上表判讀，不預設勝出，不宣稱顯著 |",
              "| RIPR 引導、SMT、LLM 有額外價值 | 部分 RIPR 僅供診斷 | 未驗證，需接入及消融 |",
              "| 原始平台可直接提供新版功能 | 原始系統回歸檢查 | 尚未成立；先處理探針與 pair 正確性 |",
              "| 能偵測未見真實錯誤 | 沒有真實 bug-fix pairs | 未驗證，不能以 synthetic held-out 代替 |", ""]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
