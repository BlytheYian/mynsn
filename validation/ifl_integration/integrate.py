"""Real IFL + real Z3, offline model interface, independently verified suites."""
import ast
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAB = HERE.parent / "ifl_v2"
sys.path.insert(0, str(LAB))
from corpus import SUBJECTS
from engine import (analyze, augment, digest, execute, input_domain, killed, mutants,
                    structural_suite, valid_observation)
from run import production_hashes, verify_pair
from test_adapter import check_adapter

OUT = HERE / "artifacts"
SEEDS = [7, 19, 43]
METHODS = ["random", "boundary", "targeted"]
EXTRA = [
    dict(name="six_way_gate", domains={name: [False, True] for name in "abcdef"}, exceptions=[], source=
         "def target(a, b, c, d, e, f):\n    if a and b and c and d and e and f:\n        return 1\n    return 0\n"),
    dict(name="shipping_rule", domains={"amount": list(range(0, 9)), "member": [False, True], "region": list(range(0, 4))}, exceptions=[], source=
         "def target(amount, member, region):\n    if amount >= 4 and member:\n        fee = 0\n    else:\n        fee = 8\n    if region > 1:\n        return fee + 3\n    return fee\n"),
]


def save(name, value):
    (OUT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def capability(subject):
    unsupported = [name for name, values in subject["domains"].items()
                   if not values or any(type(v) not in (int, bool) for v in values)]
    return "unsupported-input-types:" + ",".join(unsupported) if unsupported else None


class OriginalRows:
    """On-demand original observations; baseline gets no enumeration assistance."""
    def __init__(self, subject, domain):
        self.subject, self.domain, self.cache = subject, domain, {}
        self.decisions = analyze(subject["source"])

    def __getitem__(self, index):
        if index not in self.cache:
            self.cache[index] = execute(self.subject["source"], self.domain[index], self.decisions)
        return self.cache[index]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    before = production_hashes()
    contracts = check_adapter()
    subjects = SUBJECTS + EXTRA
    registry = {s["name"]: mutants(s["source"], analyze(s["source"])) for s in subjects}
    protocol = dict(version="IFL-integration-1", seeds=SEEDS, methods=METHODS, model="existing MockLLMBackend",
                    real_llm=False, max_ifl_iterations=12, candidate_budget=8, additions=3,
                    initial_random_minimum=6, worker_timeout_seconds=45,
                    oracle="typed characterization; declared exception types only",
                    coverage="strict unique-cause from pure derived values; no unsupported inference",
                    subjects=subjects, registry=registry,
                    development_subjects=[s["name"] for s in SUBJECTS],
                    first_use_subjects=[s["name"] for s in EXTRA],
                    protected_sources=before,
                    dependencies={n: importlib.metadata.version(n) for n in ("z3-solver", "pydantic-settings", "pydantic")},
                    code_hashes={str(p.relative_to(HERE.parent)): digest(p.read_text(encoding="utf-8"))
                                 for folder in (HERE, LAB) for p in folder.glob("*.py")})
    save("protocol.json", protocol)
    protocol_hash = digest(protocol)
    statuses, frozen, v0s, subject_data = [], [], [], {}
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    # Fixed explicit settings avoid loading user API keys or .env secrets.
    env = {k: v for k, v in env.items() if not k.startswith("IFL_")}
    for subject in subjects:
        name, reason = subject["name"], capability(subject)
        if reason:
            statuses.append(dict(subject=name, status="unsupported", reason=reason))
            continue
        source_path = OUT / f"source_{name}.py"
        source_path.write_text(subject["source"], encoding="utf-8")
        domain = input_domain(subject)
        index_by_input = {digest(inputs): i for i, inputs in enumerate(domain)}
        ds = analyze(subject["source"])
        subject_data[name] = dict(subject=subject, domain=domain, originals=OriginalRows(subject, domain))
        parameters = list(subject["domains"])
        types = {key: "bool" if type(values[0]) is bool else "int" for key, values in subject["domains"].items()}
        bounds = {key: [int(min(values)), int(max(values))] for key, values in subject["domains"].items()}
        for seed in SEEDS:
            print(f"IFL + Z3: {name}, seed={seed}", flush=True)
            request = dict(subject=subject, seed=seed, source_path=str(source_path),
                           signature="target(" + ", ".join(parameters) + ")", domain_types=types, domain_bounds=bounds)
            request_path, output_path = OUT / f"request_{name}_{seed}.json", OUT / f"ifl_{name}_{seed}.json"
            save(request_path.name, request)
            try:
                process = subprocess.run([sys.executable, "-B", str(HERE / "worker.py"), str(request_path), str(output_path)],
                                         capture_output=True, text=True, encoding="utf-8", env=env, timeout=45)
                if process.returncode:
                    raise RuntimeError(process.stderr[-2000:])
                raw = json.loads(output_path.read_text(encoding="utf-8"))
            except (subprocess.TimeoutExpired, RuntimeError) as exc:
                statuses.append(dict(subject=name, seed=seed, status="worker-failed", error=str(exc)))
                continue
            status = dict(subject=name, seed=seed, status=raw["status"], error=raw.get("error"),
                          ifl_iterations=raw.get("result", {}).get("iteration_count"),
                          ifl_claimed_coverage=raw.get("result", {}).get("final_coverage"),
                          ifl_raw_suite_size=len(raw.get("result", {}).get("test_suite", [])),
                          generated_executions=len(raw["executions"]), smt_calls=len(raw["smt_calls"]),
                          mock_calls=raw["mock_calls"])
            statuses.append(status)
            # Every baseline input must have been executed by the real IFL run.
            rows, inputs, seen = [], [], set()
            for execution in raw["executions"]:
                if not execution["input_valid"] or "observation" not in execution:
                    continue
                if not valid_observation(execution["observation"], subject["exceptions"]):
                    continue
                key = digest(execution["inputs"])
                if key in seen:
                    continue
                seen.add(key)
                replayed = execute(subject["source"], execution["inputs"], ds)
                assert replayed["observation"] == execution["observation"]
                assert replayed["events"] == execution["events"]
                rows.append(replayed)
                inputs.append(execution["inputs"])
            local_suite, pairs, gaps = structural_suite(rows, ds, seed)
            for pair in pairs:
                verify_pair(rows, pair, ds)
            baseline = [index_by_input[digest(inputs[i])] for i in local_suite]
            v0 = dict(subject=name, seed=seed, source_hash=digest(subject["source"]),
                      oracle_hash=digest(protocol["oracle"]), domain_hash=digest(domain), suite=baseline,
                      candidate_inputs=inputs, candidate_rows=rows, pairs=pairs, uncovered=gaps,
                      ifl_status=raw["status"], provenance="only actual IFL executions; pair indices refer to candidate_rows")
            v0["hash"] = digest(v0)
            v0s.append(v0)
            save("baselines.json", v0s)
            status.update(verified_pairs=len(pairs), conditions=sum(d.condition_set.k for d in ds),
                          verified_suite_size=len(baseline), uncovered=gaps)
            eligible_decisions = {p["condition"].split(".")[0] for p in pairs}
            guidance = [m for m in registry[name] if m["split"] == "guidance" and m["decision"] in eligible_decisions]
            for method in METHODS:
                enhanced = augment(subject, domain, subject_data[name]["originals"], baseline,
                                   guidance, method, seed, budget=8, additions=3)
                enhanced.update(subject=name, v0_hash=v0["hash"], ifl_status=raw["status"],
                                eligible_guidance=[m["id"] for m in guidance])
                assert set(baseline) <= set(enhanced["suite"])
                assert set(enhanced["accepted"]) <= {q["input_index"] for q in enhanced["queries"] if q["killed"]}
                enhanced["hash"] = digest(enhanced)
                frozen.append(enhanced)
    save("ifl_statuses.json", statuses)
    save("frozen_suites.json", frozen)
    frozen_hash = digest(frozen)
    print("All method suites frozen; held-out evaluation starts now.", flush=True)

    scores, replay_sources, replay_cases = [], {}, []
    for name, data in subject_data.items():
        runs = [r for r in frozen if r["subject"] == name]
        if not runs:
            continue
        subject, domain, originals = data["subject"], data["domain"], data["originals"]
        selected = sorted({i for run in runs for i in run["suite"]})
        original_key = name + ":original"
        replay_sources[original_key] = subject["source"]
        for i in selected:
            replay_cases.append(dict(id=f"{original_key}:{i}", source=original_key, inputs=domain[i], expected=originals[i]["observation"]))
        observations = {}
        for mutant in registry[name]:
            key = name + ":" + mutant["id"]
            replay_sources[key] = mutant["source"]
            for i in selected:
                observation = execute(mutant["source"], domain[i])
                observations[mutant["id"], i] = observation
                replay_cases.append(dict(id=f"{key}:{i}", source=key, inputs=domain[i], expected=observation["observation"]))
        for run in runs:
            baseline = next(b for b in v0s if b["hash"] == run["v0_hash"])
            evidence = []
            for mutant in registry[name]:
                before_kills = [i for i in baseline["suite"] if killed(originals[i], observations[mutant["id"], i], subject["exceptions"])]
                after_kills = [i for i in run["suite"] if killed(originals[i], observations[mutant["id"], i], subject["exceptions"])]
                errors = [i for i in run["suite"] if not valid_observation(observations[mutant["id"], i]["observation"], subject["exceptions"])]
                evidence.append(dict(mutant=mutant["id"], split=mutant["split"], before=bool(before_kills), after=bool(after_kills),
                                     witnesses=after_kills, errors=errors))
            for query in run["queries"]:
                for mid in query["killed"]:
                    assert mid in run["eligible_guidance"]
                    assert killed(originals[query["input_index"]], observations[mid, query["input_index"]], subject["exceptions"])
            scores.append(dict(subject=name, seed=run["seed"], method=run["method"], ifl_status=run["ifl_status"],
                               baseline_size=len(baseline["suite"]), added=len(run["accepted"]), attempts=len(run["queries"]),
                               stop=run["stop"], evidence=evidence))
    assert digest(frozen) == frozen_hash
    save("replay_request.json", dict(sources=replay_sources, cases=replay_cases))
    replay = subprocess.run([sys.executable, "-B", str(LAB / "replay.py"), str(OUT / "replay_request.json")],
                            capture_output=True, text=True, encoding="utf-8", env=env, timeout=45)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    replay_result = json.loads(replay.stdout)
    after = production_hashes()
    assert after == before
    assert digest(json.loads((OUT / "protocol.json").read_text(encoding="utf-8"))) == protocol_hash
    save("protected_sources.json", dict(before=before, after=after, unchanged=True))
    report = dict(protocol_hash=protocol_hash, frozen_hash=frozen_hash, real_ifl=True, real_z3=True, real_llm=False,
                  adapter_assertions=contracts, statuses=statuses, scores=scores, replay=replay_result,
                  smt_calls=sum(s.get("smt_calls", 0) for s in statuses),
                  mock_calls=sum(s.get("mock_calls", 0) for s in statuses),
                  protected_files=len(before), sources_unchanged=True,
                  completed=sum(s["status"] == "completed" for s in statuses),
                  failed=sum(s["status"] in ("error", "worker-failed") for s in statuses),
                  unsupported=sum(s["status"] == "unsupported" for s in statuses))
    assert report["smt_calls"] > 0 and report["mock_calls"] > 0, "Required integration paths were not exercised"
    save("report.json", report)
    write_report(report)
    print(json.dumps({k: report[k] for k in ("completed", "failed", "unsupported", "smt_calls", "mock_calls", "replay", "sources_unchanged")}))


def write_report(r):
    lines = ["# IFL 整合測試報告", "", "本次直接呼叫 repository 的 IFLOrchestrator.run，使用真正 Z3；模型介面使用既有 MockLLMBackend。",
             "實驗 adapter 取代探針執行與事件配對，保留原始調度、SMT、prompt、sampler、gate 程式。尚未驗證真實 LLM 或線上 API。", "",
             f"- IFL 正常完成 {r['completed']} 次；錯誤／逾時 {r['failed']} 次；輸入型別不支援 {r['unsupported']} 類。",
             f"- 實際 SMT synthesize 呼叫 {r['smt_calls']} 次；Mock 模型呼叫 {r['mock_calls']} 次。",
             f"- Adapter 正確性檢查 {r['adapter_assertions']} 項通過；凍結觀察重播 {r['replay']['cases']} 次，失敗 {len(r['replay']['failures'])} 次。",
             f"- {r['protected_files']} 個原始 tracked 檔案 SHA-256 一致。", "",
             "## IFL 執行與重新驗證", "", "V0 僅從 IFL 實際執行過的候選配對，沒有用有限域窮舉補足。",
             "原始 test_suite 可能沒有保存 pair 兩端，因此以完整 IFL 候選池重新驗證、一次納入 pair 兩端。",
             "原始 final_coverage 只列為診斷；adapter 的 event coverage 與輸出 V0 都必須有完整且可重播的 pair。",
             "不對局部狀態做整個程式的精確符號模型，因此停用預先不可行排除；SMT 在實際 IFL 迴圈中仍照常生成。", "",
             "| 函式 | Seed | IFL 狀態 | 迭代 | SMT / Mock 呼叫 | 驗證 pair／條件 | V0 大小 | 原因 |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for s in r["statuses"]:
        lines.append(f"| {s['subject']} | {s.get('seed','—')} | {s['status']} | {s.get('ifl_iterations','—')} | "
                     f"{s.get('smt_calls',0)} / {s.get('mock_calls',0)} | {s.get('verified_pairs','—')}/{s.get('conditions','—')} | "
                     f"{s.get('verified_suite_size','—')} | {s.get('reason') or s.get('error') or ''} |")
    lines += ["", "## 固定 V0 後的補強", "",
              "三方法均使用同一 V0、固定 Oracle、8 個候選／3 個新增測試上限；guidance 只挑戰已有 pair 的決策。",
              "所有方法凍結後才執行 held-out。下表分母含全部生成 mutants，survivors 不排除或當作等價；這次沒有做全域等價判定。",
              "舊語料已在上一輪觀察過 mutants，只能作開發回歸。新增語料 six_way_gate／shipping_rule 的 split 在執行前保存；仍屬合成資料。",
              "IFL 發生錯誤的 run 只保留部分候選作診斷，不納入下列成功整合成效表。", "",
              "| 語料 | 方法 | Guidance 基線 → 補強（跨 seeds 加總） | Held-out 基線 → 補強（跨 seeds 加總） |",
              "| --- | --- | --- | --- |"]
    for label, names in (("舊語料回歸", {s["name"] for s in SUBJECTS}), ("新增語料", {s["name"] for s in EXTRA})):
        for method in METHODS:
            rows = [s for s in r["scores"] if s["subject"] in names and s["method"] == method and s["ifl_status"] == "completed"]
            counts = []
            for split in ("guidance", "heldout"):
                evidence = [e for s in rows for e in s["evidence"] if e["split"] == split]
                counts.append(f"{sum(e['before'] for e in evidence)} → {sum(e['after'] for e in evidence)} / {len(evidence)}")
            lines.append(f"| {label} | {method} | {counts[0]} | {counts[1]} |")
    lines += ["", "## 結論與限制", "",
              "此結果用來判斷 IFL→候選驗證→V0→挑戰補強→凍結→獨立重播的接口是否接通，不是線上 LLM 能力評估。",
              "純條件邏輯值來自未插樁執行的局部狀態推導，並非認證 MC/DC。程序有逾時與 Python 步數限制，僅供可信 fixture。",
              "未支援型別、IFL 錯誤、未覆蓋與 survivor 均保留。原始系統的已知缺陷尚未修入生產程式。",
              "原始 IFL 的較大領域／helper／局部變數建模，以及真正 LLM 的策略效果，仍需後續驗證。", "",
              "重跑：`validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_integration/integrate.py`。",
              "重播：`validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_v2/replay.py validation/ifl_integration/artifacts/replay_request.json`。", ""]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
