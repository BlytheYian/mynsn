"""Known regressions must be fixed by experimental hooks, not hidden in reports."""
from adapter import EventCoverage, ExperimentalIFL
from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.models.probe_record import ProbeLog, ProbeRecord
from engine import analyze


def check_adapter():
    source = "def target(a, b):\n    if a and b:\n        return 1\n    return 0\n"
    conds = analyze(source)[0].condition_set
    engine = EventCoverage()
    missing = ProbeLog(records=[ProbeRecord("a", "D1.c1", False, False), ProbeRecord("b", "D1.c1", True, True)])
    assert engine.build_matrix(conds, missing).coverage_ratio == 0
    complete = ProbeLog(records=missing.records + [ProbeRecord("a", "D1.c2", True, False), ProbeRecord("b", "D1.c2", True, True)])
    assert engine.build_matrix(conds, complete).coverage_ratio == 0.5

    config = IFLConfig(_env_file=None, domain_types={"n": "int"}, domain_bounds={"n": [0, 3]}, llm_retry_delay=0)
    subject = dict(domains={"n": [0, 1, 2, 3]}, exceptions=[])
    runner = ExperimentalIFL(config, MockLLMBackend([]), subject)
    source = "def target(n):\n    i = 0\n    while i < n:\n        i += 1\n    return i\n"
    runner.decisions = analyze(source)
    log = ProbeLog()
    runner._run_test(source, {"n": 2}, log)
    assert runner.executions[-1]["observation"]["value"] == 2
    assert [r.decision for r in log.records] == [True, True, False]
    assert [r.invocation for r in log.records] == [1, 2, 3]
    runner._run_test(source, {"n": 0}, log)
    assert runner.engine.build_matrix(runner.decisions[0].condition_set, log).coverage_ratio == 1
    runner._run_test(source, {"n": 0, "extra": 1}, log)
    assert runner.executions[-1]["status"] == "invalid-input"

    source = "def target(n):\n    seen = []\n    def touch():\n        seen.append(1)\n        return True\n    if n > 0 or touch():\n        return len(seen)\n    return -1\n"
    runner.decisions = analyze(source)
    log = ProbeLog()
    runner._run_test(source, {"n": 1}, log)
    assert runner.executions[-1]["observation"]["value"] == 0
    assert runner.executions[-1]["events"][0]["vector"] == [True, None]
    assert runner.engine.build_matrix(runner.decisions[0].condition_set, log).coverage_ratio == 0
    return 10


def test_experimental_adapter():
    check_adapter()


if __name__ == "__main__":
    print(f"Adapter regression assertions passed: {check_adapter()}")
