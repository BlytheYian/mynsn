"""Load an instrumented Python module with an explicit runtime contract."""
from __future__ import annotations

import importlib
import sys
import types
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass
class ExecutionObservation:
    test_id: str
    status: str
    value_type: str | None = None
    value_repr: str | None = None
    exception_type: str | None = None
    exception_message: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        return asdict(self)


class RuntimeAdapter:
    """Preserve package imports, resolve dotted callables, and reset known state."""

    def __init__(self, module_name: str = "", import_paths: list[str] | None = None,
                 reset_hook: str = "") -> None:
        self.module_name = module_name
        self.import_paths = [str(Path(path).resolve()) for path in import_paths or []]
        self.reset_hook = reset_hook

    def load(self, source_path: str | Path, instrumented_source: str,
             bindings: dict[str, Any] | None = None) -> types.ModuleType:
        path = Path(source_path).resolve()
        # A package module must import from its project root.  Putting its own
        # directory first shadows stdlib names (for example tornado/platform.py).
        import_paths = self.import_paths or [str(path.parent)]
        for import_path in reversed(import_paths):
            if import_path not in sys.path:
                sys.path.insert(0, import_path)
        name = self.module_name or f"_ifl_inst_{path.stem}"
        package = name.rpartition(".")[0]
        if package:
            # Initialise the parent before replacing its child.  Some packages
            # re-export that child during __init__, which otherwise sees a
            # half-executed instrumented module.
            importlib.import_module(package)
        module = types.ModuleType(name)
        module.__file__ = str(path)
        module.__package__ = package
        module.__dict__.update(bindings or {})
        previous = sys.modules.get(name)
        sys.modules[name] = module
        try:
            exec(compile(instrumented_source, str(path), "exec"), module.__dict__)  # noqa: S102
        except Exception:
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
            raise
        return module

    @staticmethod
    def resolve(module: types.ModuleType, dotted_name: str) -> Any:
        value: Any = module
        for part in dotted_name.split("."):
            if not part:
                raise ValueError("runtime callable cannot contain an empty path segment")
            value = getattr(value, part)
        if not callable(value):
            raise TypeError(f"runtime entrypoint {dotted_name!r} is not callable")
        return value

    def reset(self, module: types.ModuleType) -> None:
        if self.reset_hook:
            self.resolve(module, self.reset_hook)()

    def build_scenario(self, builder_path: str, module: types.ModuleType,
                       test_case: dict[str, Any]) -> dict[str, Any] | None:
        """Build one controlled real-world call from a dotted external hook."""
        if not builder_path:
            return None
        module_path, separator, name = builder_path.rpartition(":")
        if not separator:
            module_path, _, name = builder_path.rpartition(".")
        if not module_path or not name:
            raise ValueError("runtime_scenario_builder must be 'module:function'")
        for import_path in reversed(self.import_paths):
            # A fixed/buggy replay can run sequentially in one interpreter.
            # Move the current worktree ahead of a prior worktree, rather than
            # retaining whichever package happened to be imported first.
            if import_path in sys.path:
                sys.path.remove(import_path)
            sys.path.insert(0, import_path)
        builder = getattr(importlib.import_module(module_path), name)
        scenario = builder(module, dict(test_case))
        if not isinstance(scenario, dict) or not callable(scenario.get("callable")):
            raise TypeError("scenario builder must return {'callable': callable, ...}")
        return scenario
