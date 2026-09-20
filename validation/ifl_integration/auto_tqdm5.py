"""Record a bounded automatic IFL run against the fixed Tqdm-5 module."""
import json
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "external" / "full_runs" / "tqdm-5-fixed"
OUT = HERE / "artifacts" / "auto_tqdm5"


def main():
    config = IFLConfig(_env_file=None, func_name="tqdm", func_signature="tqdm(mode)",
                       domain_types={"mode": "str"}, domain_values={"mode": ["enabled", "disabled"]},
                       runtime_module_name="tqdm._tqdm", runtime_import_paths=[str(ROOT)],
                       runtime_scenario_builder="validation.ifl_integration.full_project_scenarios:tqdm_5",
                       min_initial_random=2, max_iterations=1, llm_retry_delay=0)
    result = IFLOrchestrator(config, MockLLMBackend([])).run(ROOT / "tqdm/_tqdm.py")
    report = {"coverage": result.final_coverage, "test_count": len(result.test_suite),
              "modes": [case.get("mode") for case in result.test_suite],
              "execution_statuses": sorted({row["status"] for row in result.execution_log}),
              "unsupported_smt_gaps": sum(row.startswith("SMT_UNSUPPORTED") for row in result.failure_log),
              "limit": "post-hoc runtime regression after the pair was observed; not held-out effectiveness evidence"}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert "disabled" in report["modes"] and report["execution_statuses"] == ["return"]
    print(json.dumps(report))


if __name__ == "__main__":
    main()
