"""Controlled calls for full-project regression; each builder returns one IFL call."""
from pathlib import Path
import tempfile


def tornado_9(module, case):
    return {"callable": module.url_concat,
            "kwargs": {"url": case.get("url", "http://example.com/foo?a=b"), "args": None}}


def tornado_14(module, _case):
    def call():
        module.IOLoop.clear_current()
        loop = module.IOLoop(make_current=True)
        try:
            assert loop is module.IOLoop.current()
            try:
                module.IOLoop(make_current=True)
            except RuntimeError:
                return None
            raise AssertionError("second make_current=True did not raise RuntimeError")
        finally:
            loop.close()

    return {"callable": call, "cleanup": module.IOLoop.clear_current}


def tqdm_1(module, case):
    class Progress:
        def __init__(self, iterable, **_kwargs):
            self.iterable = iterable

        def __iter__(self):
            return iter(self.iterable)

    start = case.get("start", 5)
    items = case.get("items", ["a", "b"])

    def call():
        value = list(module.tenumerate(items, start=start, tqdm_class=Progress))
        assert value == list(enumerate(items, start))
        return value

    return {"callable": call}


def tqdm_3(module, case):
    mode = case.get("mode", "generator-empty")
    iterable = (value for value in []) if mode == "generator-empty" else [1]

    def call():
        with module.tqdm(iterable, disable=True) as progress:
            value = bool(progress)
        assert value is True
        return value

    return {"callable": call}


def tqdm_5(module, case):
    disabled = case.get("mode") == "disabled"

    def call():
        with module.tqdm(total=1, disable=disabled) as progress:
            assert bool(progress) is True
        return disabled

    return {"callable": call}


def tqdm_6_state(module, case):
    """Exercise Tqdm-6 through a small, enumerable state contract."""
    import importlib
    import sys

    # The state model is instrumented as ``module``. Reload the untouched
    # project package so fixed and buggy worktrees cannot share import cache.
    for name in [name for name in sys.modules if name == "tqdm" or name.startswith("tqdm.")]:
        del sys.modules[name]
    progress_module = importlib.import_module("tqdm._tqdm")
    iterable = (value for value in []) if case["is_generator"] else []
    progress = object.__new__(progress_module.tqdm)
    progress.iterable = iterable
    progress.disable = True
    if case["has_total"]:
        progress.total = 0

    def call():
        model_value = module.target(**case)
        return model_value, progress.__len__()

    return {"callable": call}


def tqdm_3_state(module, case):
    """Exercise Tqdm-3's public boolean conversion from a state contract."""
    import importlib
    import sys

    for name in [name for name in sys.modules if name == "tqdm" or name.startswith("tqdm.")]:
        del sys.modules[name]
    progress_module = importlib.import_module("tqdm._tqdm")
    progress = object.__new__(progress_module.tqdm)
    progress.iterable = (value for value in []) if case["is_generator"] else []
    progress.total = 1 if case["has_total"] else None
    progress.disable = True

    def call():
        model_value = module.target(**case)
        return model_value, bool(progress)

    return {"callable": call}


def tqdm_9_state(module, case):
    """Exercise Tqdm-9's SI boundary using an integer-scaled input."""
    import importlib
    import sys

    for name in [name for name in sys.modules if name == "tqdm" or name.startswith("tqdm.")]:
        del sys.modules[name]
    progress_module = importlib.import_module("tqdm._tqdm")

    def call():
        model_value = module.target(**case)
        return model_value, progress_module.format_sizeof(case["value_millis"] / 1000.0)

    return {"callable": call}


def tqdm_2(module, case):
    variant = case.get("variant", "zero")
    cases = {
        "zero": ((0, 1000, 13), "  0%|          | 0/1000 [00:13<?, ?it/s]"),
        "normal": ((231, 1000, 392), " 23%|██▎       | 231/1000 [06:32<21:44,  1.70s/it]"),
        "over": ((10000, 1000, 13), "10000it [00:13, 769.23it/s]"),
    }
    args, _expected = cases[variant]

    def call():
        return module.tqdm.format_meter(*args)

    return {"callable": call}


def luigi_32(module, case):
    value = {} if case.get("value_kind", "dict") == "dict" else []

    class DummyTask(module.Task):
        x = module.Parameter()

    return {"callable": lambda: DummyTask(x=value)}


def pysnooper_3(module, case):
    path = Path(tempfile.gettempdir()) / "ifl-pysnooper-scenario.txt"
    text = case.get("text", "ok")
    path.unlink(missing_ok=True)

    def call():
        module.get_write_function(str(path))(text)
        assert path.read_text() == text
        return text

    return {"callable": call, "cleanup": lambda: path.unlink(missing_ok=True)}
