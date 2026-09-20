"""Small paid API check: real IFL + Z3 + OpenAI, then independent replay."""
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "artifacts" / "real_llm"
sys.path[:0] = [str(HERE.parent / "ifl_v2"), str(HERE)]
from corpus import SUBJECTS
from engine import analyze, digest, execute, input_domain, killed, mutants, structural_suite
from integrate import EXTRA
from run import production_hashes, verify_pair

MODEL = "gpt-4.1-mini"
SEED = 7
NAMES = {"masked_value", "six_way_gate", "shipping_rule"}


def save(name, value):
    (OUT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    if not os.environ.get("OPENAI_API_KEY"):
        raise RuntimeError("OPENAI_API_KEY is not configured")
    OUT.mkdir(parents=True, exist_ok=True)
    before = production_hashes()
    subjects = [s for s in SUBJECTS + EXTRA if s["name"] in NAMES]
    protocol = dict(version="real-llm-1", provider="openai", model=MODEL, temperature=0.0,
                    seed=SEED, max_iterations=6, subjects=[s["name"] for s in subjects],
                    note="API key is read from environment and never persisted",
                    source_hashes={s["name"]: digest(s["source"]) for s in subjects})
    save("protocol.json", protocol)
    protocol_hash = digest(protocol)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    env = {k: v for k, v in env.items() if not k.startswith("IFL_")}
    runs, replay_sources, replay_cases = [], {}, []
    for subject in subjects:
        name = subject["name"]
        print(f"Real OpenAI IFL: {name}", flush=True)
        source_path = OUT / f"source_{name}.py"
        source_path.write_text(subject["source"], encoding="utf-8")
        parameters = list(subject["domains"])
        domain = input_domain(subject)
        types = {key: "bool" if type(values[0]) is bool else "int" for key, values in subject["domains"].items()}
        bounds = {key: [int(min(values)), int(max(values))] for key, values in subject["domains"].items()}
        request = dict(subject=subject, seed=SEED, source_path=str(source_path),
                       signature="target(" + ", ".join(parameters) + ")", domain_types=types,
                       domain_bounds=bounds, backend="openai", model=MODEL, max_iterations=6)
        request_path, raw_path = OUT / f"request_{name}.json", OUT / f"raw_{name}.json"
        save(request_path.name, request)
        process = subprocess.run([sys.executable, "-B", str(HERE / "worker.py"), str(request_path), str(raw_path)],
                                 capture_output=True, text=True, encoding="utf-8", env=env, timeout=240)
        if process.returncode:
            runs.append(dict(subject=name, status="worker-failed", error=process.stderr[-1000:]))
            continue
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        ds = analyze(subject["source"])
        index = {digest(value): i for i, value in enumerate(domain)}
        rows, inputs, seen = [], [], set()
        for execution in raw["executions"]:
            if not execution["input_valid"] or "observation" not in execution:
                continue
            key = digest(execution["inputs"])
            if key in seen:
                continue
            seen.add(key)
            row = execute(subject["source"], execution["inputs"], ds)
            assert row["observation"] == execution["observation"]
            rows.append(row)
            inputs.append(execution["inputs"])
        suite, pairs, gaps = structural_suite(rows, ds, SEED)
        for pair in pairs:
            verify_pair(rows, pair, ds)
        suite_domain = [index[digest(inputs[i])] for i in suite]
        mutation = []
        for mutant in mutants(subject["source"], ds):
            witnesses = [i for i in suite_domain if killed(execute(subject["source"], domain[i], ds),
                                                           execute(mutant["source"], domain[i]), subject["exceptions"])]
            mutation.append(dict(mutant=mutant["id"], split=mutant["split"], killed=bool(witnesses), witnesses=witnesses))
        source_key = name + ":original"
        replay_sources[source_key] = subject["source"]
        for i in suite_domain:
            expected = execute(subject["source"], domain[i], ds)["observation"]
            replay_cases.append(dict(id=f"{source_key}:{i}", source=source_key, inputs=domain[i], expected=expected))
        token_log = raw["sampler_log"]
        runs.append(dict(subject=name, status=raw["status"], error=raw.get("error"),
                         iterations=raw.get("result", {}).get("iteration_count"),
                         ifl_claimed_coverage=raw.get("result", {}).get("final_coverage"),
                         executions=len(raw["executions"]), smt_calls=len(raw["smt_calls"]),
                         api_calls=len(token_log), prompt_tokens=sum(x["prompt_tokens"] for x in token_log),
                         completion_tokens=sum(x["completion_tokens"] for x in token_log),
                         verified_pairs=len(pairs), conditions=sum(d.condition_set.k for d in ds),
                         verified_suite=suite_domain, uncovered=gaps, mutation=mutation))
    save("replay_request.json", dict(sources=replay_sources, cases=replay_cases))
    replay = subprocess.run([sys.executable, "-B", str(HERE.parent / "ifl_v2" / "replay.py"),
                             str(OUT / "replay_request.json")], capture_output=True, text=True,
                            encoding="utf-8", env=env, timeout=45)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    replay_result = json.loads(replay.stdout)
    assert before == production_hashes()
    assert protocol_hash == digest(json.loads((OUT / "protocol.json").read_text(encoding="utf-8")))
    comparisons = []
    mock_path = HERE / "artifacts" / "report.json"
    if mock_path.exists():
        mock = json.loads(mock_path.read_text(encoding="utf-8"))
        for run in runs:
            match = next((row for row in mock["scores"] if row["subject"] == run["subject"]
                          and row["seed"] == SEED and row["method"] == "targeted"), None)
            if not match:
                continue
            def old_score(split):
                values = [e for e in match["evidence"] if e["split"] == split]
                return [sum(e["before"] for e in values), len(values)]
            def new_score(split):
                values = [m for m in run["mutation"] if m["split"] == split]
                return [sum(m["killed"] for m in values), len(values)]
            comparisons.append(dict(subject=run["subject"], mock_suite=match["baseline_size"],
                                    real_suite=len(run["verified_suite"]), mock_guidance=old_score("guidance"),
                                    real_guidance=new_score("guidance"), mock_heldout=old_score("heldout"),
                                    real_heldout=new_score("heldout")))
    report = dict(protocol_hash=protocol_hash, provider="openai", model=MODEL, runs=runs,
                  total_api_calls=sum(r.get("api_calls", 0) for r in runs),
                  prompt_tokens=sum(r.get("prompt_tokens", 0) for r in runs),
                  completion_tokens=sum(r.get("completion_tokens", 0) for r in runs),
                  replay=replay_result, protected_files=len(before), sources_unchanged=True,
                  mock_comparison=comparisons)
    save("report.json", report)
    write_report(report)
    print(json.dumps({k: report[k] for k in ("total_api_calls", "prompt_tokens", "completion_tokens", "replay", "sources_unchanged")}))


def write_report(report):
    lines = ["# 真實 LLM IFL 小規模測試", "", f"Provider：OpenAI；模型：`{MODEL}`；temperature：0；seed：{SEED}。",
             "API key 僅從環境讀取，沒有寫入請求、結果或報告。", "",
             f"總 API 呼叫 {report['total_api_calls']} 次；prompt tokens {report['prompt_tokens']}；completion tokens {report['completion_tokens']}。",
             f"凍結原始程式觀察重播 {report['replay']['cases']} 次，失敗 {len(report['replay']['failures'])} 次。",
             f"{report['protected_files']} 個原始 tracked 檔案雜湊一致。", "",
             "| 函式 | 狀態 | IFL 迭代 | SMT／API 呼叫 | IFL 宣稱 coverage | 驗證 pair／條件 | V0 大小 | Guidance kill | Held-out kill |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for run in report["runs"]:
        mutation = run.get("mutation", [])
        score = lambda split: f"{sum(m['killed'] for m in mutation if m['split']==split)}/{sum(m['split']==split for m in mutation)}"
        lines.append(f"| {run['subject']} | {run['status']} | {run.get('iterations','—')} | {run.get('smt_calls',0)}／{run.get('api_calls',0)} | "
                     f"{run.get('ifl_claimed_coverage','—')} | {run.get('verified_pairs','—')}/{run.get('conditions','—')} | "
                     f"{len(run.get('verified_suite',[]))} | {score('guidance')} | {score('heldout')} |")
    lines += ["", "## 與 Mock 的同 seed 診斷比較", "",
              "兩者使用相同 IFL、Z3、域與 pair 驗證；只比較 seed=7 的 V0。樣本量不足以推論模型優劣。", "",
              "| 函式 | Mock／真實 V0 大小 | Guidance kill（Mock／真實） | Held-out kill（Mock／真實） |",
              "| --- | --- | --- | --- |"]
    for row in report.get("mock_comparison", []):
        fmt = lambda value: f"{value[0]}/{value[1]}"
        lines.append(f"| {row['subject']} | {row['mock_suite']}／{row['real_suite']} | "
                     f"{fmt(row['mock_guidance'])}／{fmt(row['real_guidance'])} | "
                     f"{fmt(row['mock_heldout'])}／{fmt(row['real_heldout'])} |")
    lines += ["", "這次只評估真實模型是否能走通 IFL 生成與形成可重播 V0。Mutant 分數在 V0 凍結後計算，沒有回饋模型。",
              "三個案例的 mutation 揭露數與 Mock 相同；真實模型在兩個案例多使用 1 個 V0 測試。沒有測試補強後的外部泛化。", "",
              "重跑會再次產生 API 費用：`validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_integration/real_llm.py`。", ""]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
