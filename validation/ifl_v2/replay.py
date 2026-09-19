"""Replay frozen observations in a fresh process without the lab engine.

Trusted fixtures only. Trace limits Python loops, not blocking native calls.
"""
import copy
import json
import sys
from pathlib import Path


class ReplayLimit(Exception):
    pass


def observe(source, inputs):
    steps = 0
    previous = sys.gettrace()

    def guard(frame, event, arg):
        nonlocal steps
        if frame.f_code.co_filename != "<frozen-replay>":
            return None
        if event == "line":
            steps += 1
            if steps > 2000:
                raise ReplayLimit()
        return guard

    try:
        namespace = {}
        sys.settrace(guard)
        exec(compile(source, "<frozen-replay>", "exec"), namespace)
        value = namespace["target"](**copy.deepcopy(inputs))
        result = dict(status="return", type=type(value).__name__, value=value)
    except ReplayLimit:
        result = dict(status="step-limit")
    except Exception as exc:
        result = dict(status="exception", type=type(exc).__name__, message=str(exc))
    finally:
        sys.settrace(previous)
    return json.loads(json.dumps(result))


def validate(path):
    request = json.loads(Path(path).read_text(encoding="utf-8"))
    failures = []
    for case in request["cases"]:
        actual = observe(request["sources"][case["source"]], case["inputs"])
        if actual != case["expected"]:
            failures.append(dict(id=case["id"], expected=case["expected"], actual=actual))
    return dict(cases=len(request["cases"]), failures=failures, passed=not failures)


if __name__ == "__main__":
    result = validate(sys.argv[1])
    print(json.dumps(result))
    raise SystemExit(0 if result["passed"] else 1)
