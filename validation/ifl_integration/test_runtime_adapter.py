"""Small regression checks for package, reset, finite-value, and class runtimes."""
import random
import tempfile
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator


def runner(config):
    return IFLOrchestrator(config, MockLLMBackend([]))


def local_source_checks():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "subject.py"
        source.write_text(
            "state = 0\n"
            "def reset():\n    global state\n    state = 0\n"
            "def target(flag, label):\n"
            "    global state\n"
            "    state += 1\n"
            "    if flag and label == 'ok':\n        return state\n"
            "    return -state\n",
            encoding="utf-8",
        )
        config = IFLConfig(_env_file=None, func_name="target", domain_types={"flag": "bool", "label": "str"},
                           domain_values={"label": ["ok", "no"]}, runtime_reset_hook="reset", llm_retry_delay=0)
        subject = runner(config)
        decisions, module, log = subject._prepare(source)
        random.seed(7)
        generated = subject._generate_random_test(decisions[0], config.domain_types,
                                                  config.domain_bounds, config.domain_values)
        assert generated["label"] in {"ok", "no"}
        subject._run_test(module, {"flag": True, "label": "ok"}, log)
        subject._run_test(module, {"flag": True, "label": "ok"}, log)
        assert [row["value_repr"] for row in subject.execution_log] == ["1", "1"]


def class_factory_check():
    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / "subject.py"
        source.write_text(
            "class Counter:\n"
            "    def __init__(self, start):\n        self.start = start\n"
            "    def decide(self, flag):\n"
            "        if flag:\n            return self.start + 1\n"
            "        return self.start - 1\n",
            encoding="utf-8",
        )
        config = IFLConfig(_env_file=None, func_name="unused", domain_types={"start": "int", "flag": "bool"},
                           domain_bounds={"start": [0, 5]}, runtime_factory="Counter",
                           runtime_constructor_fields=["start"], runtime_method="decide", llm_retry_delay=0)
        subject = runner(config)
        _, module, log = subject._prepare(source)
        subject._run_test(module, {"start": 4, "flag": True}, log)
        assert subject.execution_log[-1]["status"] == "return"
        assert subject.execution_log[-1]["value_repr"] == "5"


def tqdm_package_check():
    root = Path("validation/external/full_runs/tqdm-1-fixed").resolve()
    source = root / "tqdm/contrib/__init__.py"
    config = IFLConfig(_env_file=None, func_name="tenumerate",
                       func_signature="tenumerate(iterable, start=0, total=None, tqdm_class=None)",
                       domain_types={"start": "int"}, domain_bounds={"start": [0, 5]},
                       runtime_module_name="tqdm.contrib", runtime_import_paths=[str(root)], llm_retry_delay=0)
    subject = runner(config)
    _, module, log = subject._prepare(source)
    progress = type("Progress", (), {
        "__init__": lambda self, iterable, **kwargs: setattr(self, "iterable", iterable),
        "__iter__": lambda self: iter(self.iterable),
    })
    subject._run_test(module, {"iterable": ["a"], "start": 5, "total": None, "tqdm_class": progress}, log)
    assert subject.execution_log[-1]["status"] == "return"


if __name__ == "__main__":
    local_source_checks()
    class_factory_check()
    tqdm_package_check()
    print("Runtime adapter assertions passed: 6")
