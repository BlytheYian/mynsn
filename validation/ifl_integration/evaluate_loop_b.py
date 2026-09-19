"""Run a sealed Loop B control: guidance mutants are never reused as held-out."""
import json
import random
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator


OUT = Path(__file__).resolve().parent / "artifacts" / "loop_b"
SOURCE = """def target(x, y, z):
    if x > 0:
        return y < 0
    return z > 0
"""


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    source_path = OUT / "subject.py"
    source_path.write_text(SOURCE, encoding="utf-8")
    random.seed(7)
    config = IFLConfig(
        _env_file=None, func_name="target", func_signature="target(x, y, z)",
        domain_types={"x": "int", "y": "int", "z": "int"},
        domain_bounds={"x": [-100, 100], "y": [-100, 100], "z": [-100, 100]},
        min_initial_random=6, max_iterations=1, loop_b_enabled=True,
        loop_b_guidance_mutants=2, loop_b_heldout_mutants=1,
        loop_b_candidate_budget=8, llm_retry_delay=0,
    )
    result = IFLOrchestrator(config, MockLLMBackend([])).run(source_path)
    evidence = result.loop_b_evidence
    report = {
        "protocol": {
            "seed": 7, "guidance_mutants": 2, "heldout_mutants": 1,
            "candidate_budget_per_survivor": 8,
            "oracle": "original-versus-mutant return value or exception type",
            "output_frontier_source": "AST parsed before mutant registry split",
        },
        "result": evidence,
        "interpretation": (
            "This is a controlled mechanism check. It validates the split and evidence gate, "
            "not a claim that IFL is superior on external projects."
        ),
    }
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = ["# Loop B controlled experiment", "",
             "Guidance mutants and source-level output boundaries could accept tests. The held-out mutant was evaluated only after the enhanced suite was frozen.", "",
             f"- baseline tests: {evidence['baseline_size']}",
             f"- accepted Loop B tests: {evidence['accepted_count']}",
             f"- held-out mutants killed: {evidence['heldout_killed']}/{evidence['heldout_total']}", "",
             "This validates the mechanism only; external-project effectiveness still requires the same sealed protocol on a larger corpus."]
    (OUT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert {item["split"] for item in evidence["registry"]} == {"guidance", "heldout"}
    assert all(item["split"] == "heldout" for item in evidence["heldout"])
    print(json.dumps({"accepted": evidence["accepted_count"], "heldout": evidence["heldout_killed"],
                      "total": evidence["heldout_total"]}))


if __name__ == "__main__":
    main()
