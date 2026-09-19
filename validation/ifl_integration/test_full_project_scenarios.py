"""Exercise fixed and buggy full-project worktrees through IFL's scenario hook."""
from pathlib import Path
import collections
import collections.abc

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator

ROOT = Path("validation/external/full_runs").resolve()
CASES = [
    ("tornado-9", "tornado/httputil.py", "tornado.httputil", "url_concat", "tornado_9", {"url": "http://example.com/foo?a=b"}),
    ("tornado-14", "tornado/ioloop.py", "tornado.ioloop", "IOLoop", "tornado_14", {}),
    ("tqdm-1", "tqdm/contrib/__init__.py", "tqdm.contrib", "tenumerate", "tqdm_1", {"start": 5, "items": ["a", "b"]}),
    ("tqdm-3", "tqdm/_tqdm.py", "tqdm._tqdm", "tqdm", "tqdm_3", {"mode": "generator-empty"}),
    ("pysnooper-3", "pysnooper/pysnooper.py", "pysnooper.pysnooper", "get_write_function", "pysnooper_3", {"text": "ok"}),
]


def run(case, version):
    case_id, source_name, module_name, func_name, builder, inputs = case
    root = ROOT / f"{case_id}-{version}"
    config = IFLConfig(_env_file=None, func_name=func_name, runtime_module_name=module_name,
                       runtime_import_paths=[str(root)],
                       runtime_scenario_builder=f"validation.ifl_integration.full_project_scenarios:{builder}",
                       llm_retry_delay=0)
    if case_id == "tornado-9":
        collections.MutableMapping = collections.abc.MutableMapping
    subject = IFLOrchestrator(config, MockLLMBackend([]))
    _, module, log = subject._prepare(root / source_name)
    subject._run_test(module, inputs, log)
    return subject.execution_log[-1]


def main():
    outcomes = []
    for case in CASES:
        fixed, buggy = run(case, "fixed"), run(case, "buggy")
        assert fixed["status"] == "return", (case[0], fixed)
        assert buggy["status"] == "exception", (case[0], buggy)
        outcomes.append(case[0])
    print(f"Full-project scenario assertions passed: {len(outcomes)}")


if __name__ == "__main__":
    main()
