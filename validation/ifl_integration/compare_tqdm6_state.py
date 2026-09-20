"""Fixed-first comparison on the stateful Tqdm-6 regression."""
from __future__ import annotations

import json
import random
from pathlib import Path

from validation.ifl_integration.state_contract_registry import get_contract
from validation.ifl_integration.state_contract_runner import execute, ifl_suite


HERE = Path(__file__).resolve().parent
OUT = HERE / "artifacts" / "heldout_tqdm6_state"
CONTRACT = get_contract("tqdm-6")
SEEDS = list(range(30))


def detects(suite: list[dict]) -> tuple[bool, list[dict]]:
    witnesses = []
    for case in suite:
        fixed = execute(CONTRACT, "fixed", case)
        buggy = execute(CONTRACT, "buggy", case)
        if fixed["status"] == "return" and buggy["status"] == "exception":
            witnesses.append(case)
    return bool(witnesses), witnesses


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    for seed in SEEDS:
        ifl, ifl_metadata = ifl_suite(CONTRACT, seed, loop_b=True)
        budget = len(ifl)
        rng = random.Random(seed)
        random_suite = [rng.choice(CONTRACT.cases) for _ in range(budget)]
        boundary_suite = [CONTRACT.boundary_cases[index % len(CONTRACT.boundary_cases)]
                          for index in range(budget)]
        for method, suite in (("ifl", ifl), ("random", random_suite), ("boundary", boundary_suite)):
            detected, witnesses = detects(suite)
            rows.append({"seed": seed, "method": method, "budget": budget, "suite": suite,
                         "detected": detected, "witnesses": witnesses,
                         "metadata": ifl_metadata if method == "ifl" else {}})
    methods = {method: {"detected_runs": sum(r["detected"] for r in rows if r["method"] == method),
                        "runs": len(SEEDS),
                        "mean_budget": sum(r["budget"] for r in rows if r["method"] == method) / len(SEEDS)}
               for method in ("ifl", "random", "boundary")}
    report = {
        "protocol": {"pair": CONTRACT.pair, "seeds": SEEDS, "initial_random_budget": 2,
                     "loop_b_enabled": True,
                     "oracle": CONTRACT.oracle, "methods": list(methods),
                     "state_domain": CONTRACT.cases,
                     "fixed_commit": CONTRACT.fixed_commit,
                     "buggy_commit": CONTRACT.buggy_commit},
        "methods": methods, "runs": rows,
        "limit": "The IFL backend is deterministic MockLLM; this validates state-model plumbing, not real-LLM quality.",
    }
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = ["# Tqdm-6 stateful fixed-first comparison", "",
             "Each suite is generated on the fixed commit and then run unchanged on the buggy commit.", "",
             "| Method | Detected runs | Total runs | Mean suite size |",
             "| --- | --- | --- | --- |"]
    for method, row in methods.items():
        lines.append(f"| {method} | {row['detected_runs']} | {row['runs']} | {row['mean_budget']:.2f} |")
    lines += ["", report["limit"], ""]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps(methods))


if __name__ == "__main__":
    main()
