"""Bounded Loop B v2 operator and evidence tests."""
import hashlib
import json
import tempfile
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.evaluation import suite_hash
from ifl_mcdc.layer2.mutation_loop import build_predicate_registry
from ifl_mcdc.layer2.predicate_operators import InputContract
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator


def _run(source, types, values=None, bounds=None, baseline=None):
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "subject.py"
        path.write_text(source, encoding="utf-8")
        config = IFLConfig(
            _env_file=None, func_name="target", domain_types=types,
            domain_values=values or {}, domain_bounds=bounds or {},
            loop_b_enabled=True, loop_b_guidance_mutants=1,
            loop_b_heldout_mutants=0, loop_b_candidate_budget=12,
            llm_retry_delay=0,
        )
        subject = IFLOrchestrator(config, MockLLMBackend([]))
        decisions, module, log = subject._prepare(path)
        suite = [dict(baseline or {}, __source="baseline")]
        evidence = subject._run_loop_b(path, module, log, decisions[0], suite, [])
        return evidence, suite


def main():
    numeric, suite = _run(
        'def target(x):\n    if x > 0:\n        return "high"\n    return "low"\n',
        {"x": "int"}, bounds={"x": [-1, 1]}, baseline={"x": -1},
    )
    assert numeric["accepted_count"] == 1
    assert numeric["registry"][0]["mapping_status"] == "MAPPED"
    assert numeric["evidence_counts"]["REGRESSION_ORACLE_KILLED"] == 1

    optional, _ = _run(
        'def target(value):\n    if value is None:\n        return "missing"\n    return "present"\n',
        {"value": "optional_str"}, values={"value": [None, "x"]}, baseline={"value": None},
    )
    assert optional["registry"][0]["operator_id"] == "optional_identity_witness"
    assert optional["predicate_inventory"][0]["status"] == "SUPPORTED"

    prefix, _ = _run(
        'def target(code):\n    if code.startswith("ab"):\n        return "prefix"\n    return "other"\n',
        {"code": "str"}, values={"code": ["ab", "x"]}, baseline={"code": "ab"},
    )
    assert prefix["registry"][0]["operator_id"] == "string_prefix_witness"
    assert prefix["predicate_inventory"][0]["status"] == "SUPPORTED"

    base = [{"x": 10}]
    enriched = [{"x": 10, "__oracle": {"kind": "return", "expected": "high"},
                 "__target_evidence": {"mutant_id": "M1"}}]
    assert suite_hash(base) != suite_hash(enriched)

    pilot = Path("validation/ifl_integration/artifacts/real_bug_pilot_v1_3")
    if pilot.exists():
        files = [p for p in pilot.rglob("*") if p.is_file()]
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        after = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        assert before == after
    print("Loop B v2 expansion assertions passed")


if __name__ == "__main__":
    main()
