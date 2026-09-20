"""Development-only bounded predicate expansion check.

This runner uses synthetic fixtures only.  It never reads or writes the
pilot-v1.3 result directory and never invokes the real-bug pilot runner.
"""
from __future__ import annotations

import argparse
import json
import random
import tempfile
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer2.mutation_loop import build_predicate_registry
from ifl_mcdc.layer2.predicate_operators import InputContract
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator


FIXTURES = {
    "numeric": (
        'def target(x):\n    if x > 0:\n        return "positive"\n    return "nonpositive"\n',
        {"x": "int"}, {}, {"x": [-1, 1]}, [{"x": -1}],
    ),
    "optional_identity": (
        'def target(value):\n    if value is None:\n        return "missing"\n    return "present"\n',
        {"value": "optional_str"}, {"value": [None, "x"]}, {}, [{"value": None}],
    ),
    "string_prefix": (
        'def target(code):\n    if code.startswith("ab"):\n        return "prefix"\n    return "other"\n',
        {"code": "str"}, {"code": ["ab", "x"]}, {}, [{"code": "ab"}],
    ),
}


def run(output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    result: dict[str, object] = {"status": "complete", "fixtures": {}}
    for name, (source, types, values, bounds, baseline) in FIXTURES.items():
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "subject.py"
            path.write_text(source, encoding="utf-8")
            config = IFLConfig(
                _env_file=None, func_name="target", domain_types=types,
                domain_values=values, domain_bounds=bounds, loop_b_enabled=True,
                loop_b_guidance_mutants=1, loop_b_heldout_mutants=0,
                loop_b_candidate_budget=12, llm_retry_delay=0,
            )
            orchestrator = IFLOrchestrator(config, MockLLMBackend([]))
            decisions, module, log = orchestrator._prepare(path)
            contract = InputContract(types=types, values=values, bounds=bounds)
            mutants, inventory = build_predicate_registry(
                source, decisions, contract, 4, "target"
            )
            suite = [dict(case, __source="baseline") for case in baseline]
            random.seed(0)
            evidence = orchestrator._run_loop_b(path, module, log, decisions[0], suite, [])
            result["fixtures"][name] = {
                "inventory": inventory,
                "mutants": [orchestrator._mutant_summary(m, "guidance") for m in mutants],
                "accepted_count": evidence.get("accepted_count", 0),
                "evidence_counts": evidence.get("evidence_counts", {}),
                "suite_size": len(suite),
                "suite_cases": suite,
                "eligibility_status": evidence.get("eligibility_status"),
            }
    (output / "expansion_report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, default=repr), encoding="utf-8"
    )
    lines = ["# Loop B v2 bounded expansion", "", "Synthetic development fixtures only.", ""]
    for name, data in result["fixtures"].items():
        lines.append(f"## {name}")
        lines.append(f"- mutants: {len(data['mutants'])}")
        lines.append(f"- accepted Loop B tests: {data['accepted_count']}")
        lines.append(f"- evidence: `{json.dumps(data['evidence_counts'], sort_keys=True)}`")
        lines.append(f"- eligibility: `{data['eligibility_status']}`")
        lines.append("")
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="validation/ifl_integration/artifacts/loop_b_v2_expansion")
    args = parser.parse_args()
    run(Path(args.output))


if __name__ == "__main__":
    main()
