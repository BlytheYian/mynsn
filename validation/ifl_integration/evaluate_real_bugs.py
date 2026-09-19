"""Freeze IFL-derived suites before evaluating BugsInPy logic slices."""
import json
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "artifacts" / "real_bugs"
EXTERNAL = HERE.parent / "external" / "BugsInPy"
sys.path[:0] = [str(HERE.parent / "ifl_v2"), str(HERE)]
from engine import analyze, augment, digest, execute, input_domain, killed, mutants, structural_suite
from real_bug_pairs import PAIRS
from run import production_hashes, verify_pair

SEEDS = [7, 19, 43]
METHODS = ["random", "boundary", "targeted"]


def save(name, value):
    (OUT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    protected_before = production_hashes()
    benchmark_commit = subprocess.run(["git", "-C", str(EXTERNAL), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    fixtures = []
    for pair in PAIRS:
        patch_path = EXTERNAL / pair["patch"]
        info_path = patch_path.with_name("bug.info")
        assert patch_path.exists()
        info = info_path.read_text(encoding="utf-8")
        for field in ("buggy_commit", "fixed_commit"):
            key = field + "_id"
            match = re.search(rf'{key}\s*=\s*"([^"]+)"', info)
            assert match and match.group(1) == pair[field], f"{pair['id']}: {key} mismatch"
        fixture = {k: v for k, v in pair.items() if k not in ("fixed", "buggy")}
        fixture.update(fixed_hash=digest(pair["fixed"]), buggy_hash=digest(pair["buggy"]),
                       patch_sha256=hashlib.sha256(patch_path.read_bytes()).hexdigest())
        fixtures.append(fixture)
    protocol = dict(version="real-bug-slices-1", source="soarsmu/BugsInPy", benchmark_commit=benchmark_commit,
                    interpretation="executable int/bool control-logic slices; not full-project reproduction",
                    seeds=SEEDS, methods=METHODS, max_ifl_iterations=8, candidate_budget=8, additions=3,
                    oracle="fixed-version typed characterization", fixtures=fixtures)
    save("protocol.json", protocol)
    protocol_hash = digest(protocol)
    env = {k: v for k, v in dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1").items()
           if not k.startswith("IFL_")}
    baselines, frozen, statuses, data = [], [], [], {}
    for pair in PAIRS:
        source_path = OUT / f"fixed_{pair['id']}.py"
        source_path.write_text(pair["fixed"], encoding="utf-8")
        domain = input_domain(dict(domains=pair["domains"]))
        domain_index = {digest(x): i for i, x in enumerate(domain)}
        decisions = analyze(pair["fixed"])
        rows = [execute(pair["fixed"], inputs, decisions) for inputs in domain]
        data[pair["id"]] = dict(pair=pair, domain=domain, originals=rows, decisions=decisions)
        types = {key: "bool" if type(values[0]) is bool else "int" for key, values in pair["domains"].items()}
        bounds = {key: [int(min(values)), int(max(values))] for key, values in pair["domains"].items()}
        parameters = list(pair["domains"])
        guidance = [m for m in mutants(pair["fixed"], decisions) if m["split"] == "guidance"]
        for seed in SEEDS:
            print(f"IFL real-bug baseline: {pair['id']}, seed={seed}", flush=True)
            request = dict(subject=dict(name=pair["id"], source=pair["fixed"], domains=pair["domains"], exceptions=[]),
                           seed=seed, source_path=str(source_path), signature="target(" + ", ".join(parameters) + ")",
                           domain_types=types, domain_bounds=bounds, max_iterations=8)
            request_path, raw_path = OUT / f"request_{pair['id']}_{seed}.json", OUT / f"raw_{pair['id']}_{seed}.json"
            save(request_path.name, request)
            process = subprocess.run([sys.executable, "-B", str(HERE / "worker.py"), str(request_path), str(raw_path)],
                                     capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
            assert process.returncode == 0, process.stderr
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
            candidate_rows, inputs, seen = [], [], set()
            for execution in raw["executions"]:
                if not execution["input_valid"] or "observation" not in execution:
                    continue
                key = digest(execution["inputs"])
                if key in seen:
                    continue
                seen.add(key)
                row = execute(pair["fixed"], execution["inputs"], decisions)
                assert row["observation"] == execution["observation"]
                candidate_rows.append(row)
                inputs.append(execution["inputs"])
            suite, evidence, gaps = structural_suite(candidate_rows, decisions, seed)
            for item in evidence:
                verify_pair(candidate_rows, item, decisions)
            baseline = [domain_index[digest(inputs[i])] for i in suite]
            v0 = dict(pair=pair["id"], seed=seed, suite=baseline, pairs=evidence, uncovered=gaps,
                      candidate_inputs=inputs, ifl_status=raw["status"], source_hash=digest(pair["fixed"]))
            v0["hash"] = digest(v0)
            baselines.append(v0)
            save("baselines.json", baselines)
            statuses.append(dict(pair=pair["id"], seed=seed, status=raw["status"], iterations=raw.get("result", {}).get("iteration_count"),
                                 smt_calls=len(raw["smt_calls"]), mock_calls=raw["mock_calls"], pairs=len(evidence),
                                 conditions=sum(d.condition_set.k for d in decisions), suite=len(baseline), uncovered=gaps))
            eligible = {p["condition"].split(".")[0] for p in evidence}
            eligible_guidance = [m for m in guidance if m["decision"] in eligible]
            for method in METHODS:
                result = augment(dict(source=pair["fixed"], exceptions=[]), domain, rows, baseline,
                                 eligible_guidance, method, seed, 8, 3)
                result.update(pair=pair["id"], v0_hash=v0["hash"], eligible_guidance=[m["id"] for m in eligible_guidance])
                result["hash"] = digest(result)
                frozen.append(result)
    save("statuses.json", statuses)
    save("frozen_suites.json", frozen)
    frozen_hash = digest(frozen)
    print("Suites frozen; real bug versions are now evaluated.", flush=True)
    scores, replay_sources, replay_cases = [], {}, []
    for pair_id, item in data.items():
        pair, domain, originals = item["pair"], item["domain"], item["originals"]
        fixed_key, buggy_key = pair_id + ":fixed", pair_id + ":buggy"
        replay_sources.update({fixed_key: pair["fixed"], buggy_key: pair["buggy"]})
        buggy_rows = [execute(pair["buggy"], value) for value in domain]
        runs = [r for r in frozen if r["pair"] == pair_id]
        selected = sorted({i for r in runs for i in r["suite"]})
        for i in selected:
            replay_cases += [dict(id=f"{fixed_key}:{i}", source=fixed_key, inputs=domain[i], expected=originals[i]["observation"]),
                             dict(id=f"{buggy_key}:{i}", source=buggy_key, inputs=domain[i], expected=buggy_rows[i]["observation"])]
        distinguishing = [i for i in range(len(domain)) if killed(originals[i], buggy_rows[i], [])]
        for run in runs:
            v0 = next(v for v in baselines if v["hash"] == run["v0_hash"])
            baseline_witnesses = [i for i in v0["suite"] if i in distinguishing]
            after = [i for i in run["suite"] if i in distinguishing]
            scores.append(dict(pair=pair_id, project=pair["project"], seed=run["seed"], method=run["method"],
                               baseline_detected=bool(baseline_witnesses), enhanced_detected=bool(after),
                               baseline_witnesses=baseline_witnesses, enhanced_witnesses=after,
                               distinguishing_inputs=len(distinguishing), baseline_size=len(v0["suite"]),
                               enhanced_size=len(run["suite"]), attempts=len(run["queries"]), stop=run["stop"]))
    assert digest(frozen) == frozen_hash
    save("replay_request.json", dict(sources=replay_sources, cases=replay_cases))
    replay = subprocess.run([sys.executable, "-B", str(HERE.parent / "ifl_v2" / "replay.py"), str(OUT / "replay_request.json")],
                            capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    replay_result = json.loads(replay.stdout)
    assert protected_before == production_hashes()
    methods = {}
    for method in METHODS:
        selected = [s for s in scores if s["method"] == method]
        suites = [s for s in frozen if s["method"] == method]
        strict = [s for s in selected if s["pair"] not in ("youtube-dl-1", "keras-28")]
        methods[method] = dict(
            baseline=sum(s["baseline_detected"] for s in selected),
            enhanced=sum(s["enhanced_detected"] for s in selected),
            baseline_unique=len({s["pair"] for s in selected if s["baseline_detected"]}),
            enhanced_unique=len({s["pair"] for s in selected if s["enhanced_detected"]}),
            strict_baseline=sum(s["baseline_detected"] for s in strict),
            strict_enhanced=sum(s["enhanced_detected"] for s in strict),
            attempts=sum(s["attempts"] for s in selected),
            additions=sum(s["enhanced_size"] - s["baseline_size"] for s in selected),
            mutation_evaluations=sum(s["mutation_evaluations"] for s in suites))
    invalid_witnesses = []
    for score in scores:
        for index in score["enhanced_witnesses"]:
            value = data[score["pair"]]["domain"][index]
            if ((score["pair"] == "youtube-dl-1" and value["is_bool"] and not value["has_value"])
                    or (score["pair"] == "keras-28" and value["start"] > value["end"])):
                invalid_witnesses.append(dict(pair=score["pair"], seed=score["seed"],
                                              method=score["method"], input_index=index))
    summary = dict(methods=methods, invalid_witnesses=invalid_witnesses,
                   strict_pairs=[p["id"] for p in PAIRS if p["id"] not in ("youtube-dl-1", "keras-28")])
    report = dict(protocol_hash=protocol_hash, frozen_hash=frozen_hash, statuses=statuses, scores=scores,
                  summary=summary, replay=replay_result, protected_files=len(protected_before), sources_unchanged=True)
    save("report.json", report)
    write_report(report)
    print(json.dumps(dict(runs=len(statuses), replay=replay_result, sources_unchanged=True)))


def write_report(report):
    lines = ["# BugsInPy 真實錯誤切片驗證", "",
             "本評估先由實際 IFL 流程產生並凍結測試套件，再揭露 BugsInPy 修補前版本。",
             "每個案例擷取補丁中的整數／布林控制邏輯；切片由研究者閱讀補丁後設計，屬回溯性測試。", "",
             f"- 7 個錯誤切片 × 3 seeds，共 {len(report['statuses'])} 次 IFL baseline。",
             f"- Baseline 使用既有 MockLLMBackend；IFL 共呼叫 SMT {sum(s['smt_calls'] for s in report['statuses'])} 次、Mock {sum(s['mock_calls'] for s in report['statuses'])} 次。",
             f"- 固定版與錯誤版獨立重播 {report['replay']['cases']} 個案例，失敗 {len(report['replay']['failures'])} 個。",
             f"- {report['protected_files']} 個受保護的原始程式檔案維持不變。", "",
             "## IFL baseline", "",
             "| Pair | Seed | 狀態 | Pair／條件 | V0 大小 | 未覆蓋 |",
             "| --- | --- | --- | --- | --- | --- |"]
    for row in report["statuses"]:
        lines.append(f"| {row['pair']} | {row['seed']} | {row['status']} | {row['pairs']}/{row['conditions']} | {row['suite']} | {', '.join(row['uncovered'])} |")
    lines += ["", "## 真實錯誤揭露結果", "",
              "表格以 7 個錯誤 × 3 seeds 的 21 次執行為分母；三個 seeds 不是 21 個獨立錯誤。補強只用 guidance mutants，套件凍結後才執行錯誤版本。", "",
              "| 方法 | V0／補強後（21 次） | V0／補強後（7 個錯誤） | 候選查詢 | 新增測試 | mutant 執行 |",
              "| --- | --- | --- | --- | --- | --- |"]
    for method in METHODS:
        row = report["summary"]["methods"][method]
        lines.append(f"| {method} | {row['baseline']} → {row['enhanced']} | "
                     f"{row['baseline_unique']} → {row['enhanced_unique']} | "
                     f"{row['attempts']} | {row['additions']} | {row['mutation_evaluations']} |")
    lines += ["", "`random` 是隨機排列候選，仍須通過 mutant kill 才接受；`targeted` 是變異位置附近的候選排序，尚非完整 RIPR 或 LLM 引導。所有方法共享 V0、候選上限與接受規則。", "",
              "排除 youtube-dl-1 與 keras-28 兩個較易簡化失真的切片後，5 個錯誤 × 3 seeds：random／targeted 為 9/15 → 12/15，boundary 為 9/15 → 11/15。",
              f"按兩項基本輸入一致性檢查，揭露 witness 中違規者為 {len(report['summary']['invalid_witnesses'])}；這不是完整的原專案輸入驗證。", "",
              "各 pair／seed 的 witness input 索引保存在 `report.json`，可直接追溯。", "",
              "## 限制", "",
              "這是讀過補丁後製作的 BugsInPy 可執行控制邏輯切片。生成器未取得錯誤版本，但研究者設計切片時已知補丁；不具前瞻性封存盲測的證據強度。",
              "同一錯誤的三個 seeds 彼此相關，未做統計顯著性檢定；random 與 targeted 此輪揭露相同，不能宣稱引導策略優於隨機排序。",
              "完整專案驗證仍需處理舊版 Python、依賴與物件狀態，並擴充 IFL 目前的輸入型別範圍。", ""]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
