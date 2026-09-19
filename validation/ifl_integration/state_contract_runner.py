"""Shared execution path for registered state contracts."""
from __future__ import annotations

import json
import random
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator

from .state_contract_registry import StateContract


ROOT = Path(__file__).resolve().parents[1] / "external" / "full_projects" / "full_runs"


def config(contract: StateContract, version: str, loop_b: bool = False) -> IFLConfig:
    return IFLConfig(
        _env_file=None, func_name="target",
        runtime_module_name=f"_ifl_{contract.model}_state",
        runtime_import_paths=[str(ROOT / f"{contract.pair}-{version}")],
        runtime_scenario_builder=(
            "validation.ifl_integration.full_project_scenarios:"
            f"{contract.scenario_builder}"
        ),
        domain_types=contract.domain_types, domain_values=contract.domain_values,
        min_initial_random=2, max_iterations=4, llm_retry_delay=0,
        loop_b_enabled=loop_b, loop_b_guidance_mutants=2,
        loop_b_heldout_mutants=1, loop_b_candidate_budget=4,
        max_candidate_executions=4, max_accepted_tests=2,
        max_no_progress_attempts=4,
    )


def execute(contract: StateContract, version: str, case: dict[str, object]) -> dict:
    runner = IFLOrchestrator(config(contract, version), MockLLMBackend([]))
    _, module, log = runner._prepare(contract.model_path)
    runner._run_test(module, case, log)
    return runner.execution_log[-1]


def distinguishing_cases(contract: StateContract) -> list[dict[str, object]]:
    witnesses = []
    for case in contract.cases:
        fixed, buggy = execute(contract, "fixed", case), execute(contract, "buggy", case)
        if is_distinguishing(contract, fixed, buggy):
            witnesses.append(case)
    return witnesses


def detects(contract: StateContract, suite: list[dict[str, object]]) -> tuple[
    bool, list[dict[str, object]], dict[str, object]
]:
    witnesses = []
    fixed_pass = True
    buggy_failed = False
    for case in suite:
        fixed, buggy = execute(contract, "fixed", case), execute(contract, "buggy", case)
        fixed_pass = fixed_pass and fixed["status"] == "return"
        if is_distinguishing(contract, fixed, buggy):
            witnesses.append(case)
            buggy_failed = True
    return bool(witnesses), witnesses, {
        "fixed_result": "PASS" if fixed_pass else "FAIL",
        "buggy_result": "FAIL" if buggy_failed else "PASS",
    }


def is_distinguishing(contract: StateContract, fixed: dict, buggy: dict) -> bool:
    if contract.oracle_mode == "fixed_return_buggy_exception":
        return fixed["status"] == "return" and buggy["status"] == "exception"
    if contract.oracle_mode == "observation_diff":
        return (fixed["status"], fixed.get("value_repr"), fixed.get("exception_type")) != (
            buggy["status"], buggy.get("value_repr"), buggy.get("exception_type"))
    raise ValueError(f"unknown oracle mode: {contract.oracle_mode}")


def ifl_suite(contract: StateContract, seed: int, loop_b: bool = True) -> tuple[list[dict], dict]:
    random.seed(seed)
    backend = MockLLMBackend([json.dumps(contract.witness)] * 32)
    runner = IFLOrchestrator(config(contract, "fixed", loop_b), backend)
    result = runner.run(contract.model_path)
    suite = [{field: case[field] for field in contract.fields} for case in result.test_suite]
    differential_suite = [
        {field: case[field] for field in contract.fields}
        for case in result.enhanced_differential_suite
    ]
    return suite, {"coverage": result.final_coverage, "failures": result.failure_log,
                   "generation_version": "fixed", "buggy_feedback_used": False,
                   "iterations": result.iteration_count,
                   "candidate_executions": result.budget.get("total_candidate_executions", 0),
                   "accepted_tests": result.budget.get("total_accepted_tests", len(suite)),
                   "differential_suite": differential_suite,
                   "evidence_metrics": result.loop_b_evidence.get("metrics", {}),
                   "oracle_assertions": result.oracle_assertions,
                   "mutant_manifest": result.mutant_manifest,
                   "heldout_evaluation": result.independent_evaluation,
                   "stop_reason": result.loop_b_evidence.get("budget", {}).get(
                       "stop_reason", "completed"
                   )}
