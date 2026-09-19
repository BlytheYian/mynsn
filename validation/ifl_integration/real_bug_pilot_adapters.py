"""Container-backed adapters. Generation receives fixed-only handles."""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .real_bug_pilot_registry import PilotPair


@dataclass(frozen=True)
class Observation:
    status: str
    value: object | None
    exception_type: str | None
    stdout_hash: str
    stderr_hash: str
    exit_code: int
    elapsed_seconds: float

    def stable_value(self) -> dict[str, object | None]:
        return {"status": self.status, "value": self.value,
                "exception_type": self.exception_type}


def _program(pair: PilotPair, case: dict[str, object]) -> str:
    payload = json.dumps(case, ensure_ascii=False)
    if pair.pair_id == "black-17":
        return ("import json\nfrom black import format_str\n"
                f"c=json.loads({payload!r})\nimport signal\nsignal.alarm({pair.timeout})\n"
                f"v=format_str(c['content'], line_length={pair.line_length})\n"
                "print(json.dumps({'status':'return','value':str(v)},default=str))")
    if pair.pair_id == "youtube-dl-7":
        return ("import json\nfrom youtube_dl.utils import js_to_json\n"
                f"c=json.loads({payload!r})\nimport signal\nsignal.alarm({pair.timeout})\n"
                "print(json.dumps({'status':'return','value':js_to_json(c['code'])}))")
    if pair.pair_id == "httpie-3":
        return ("import json\nfrom httpie.sessions import Session\n"
                f"c=json.loads({payload!r}); s=Session('/tmp/ifl-session')\nimport signal\nsignal.alarm({pair.timeout})\n"
                "s.update_headers({c['name']: None if c['value'] is None else c['value'].encode('utf8')})\n"
                "print(json.dumps({'status':'return','value':s['headers']},sort_keys=True))")
    raise KeyError(pair.pair_id)


class ContainerAdapter:
    def __init__(self, pair: PilotPair) -> None:
        self.pair = pair

    def execute(self, version: str, case: dict[str, object]) -> Observation:
        expected = set(self.pair.input_schema)
        if set(case) != expected:
            raise ValueError(f"input fields must be exactly {sorted(expected)}")
        if not self.input_valid(case):
            raise ValueError("INPUT_DOMAIN_REJECTED")
        checkout = self.pair.checkout(version).resolve()
        if not checkout.is_dir():
            raise FileNotFoundError(checkout)
        command = ["docker", "run", "--rm", "--network", self.pair.network_policy,
                   "--mount", f"type=bind,src={checkout},dst=/src,readonly", "-w", "/src",
                   self.pair.image_digest, "python", "-c", _program(self.pair, case)]
        started = time.perf_counter()
        try:
            process = subprocess.run(command, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace",
                                     timeout=self.pair.timeout + 15, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("INFRASTRUCTURE_ERROR:CONTAINER_START_TIMEOUT") from exc
        elapsed = time.perf_counter() - started
        stdout, stderr = process.stdout, process.stderr
        value = None
        status = "exception"
        exception_type = None
        if process.returncode in {124, -14, 142}:
            raise RuntimeError("INFRASTRUCTURE_ERROR:TEST_TIMEOUT")
        if process.returncode != 0 and "Traceback (most recent call last)" not in stderr:
            raise RuntimeError("INFRASTRUCTURE_ERROR:CONTAINER_EXECUTION_FAILED")
        if process.returncode == 0:
            try:
                value = json.loads(stdout.strip().splitlines()[-1])["value"]
                status = "return"
            except (IndexError, KeyError, json.JSONDecodeError) as exc:
                raise RuntimeError("INFRASTRUCTURE_ERROR:INVALID_ADAPTER_OUTPUT") from exc
        else:
            for line in reversed(stderr.splitlines()):
                if ":" in line and not line.lstrip().startswith("File "):
                    exception_type = line.split(":", 1)[0].strip()
                    break
        digest = lambda text: hashlib.sha256(text.encode("utf-8")).hexdigest()
        return Observation(status, value, exception_type, digest(stdout), digest(stderr),
                           process.returncode, elapsed)

    def input_valid(self, case: dict[str, object]) -> bool:
        if self.pair.input_validator == "none":
            return True
        if self.pair.input_validator == "python-source-v1":
            value = case.get("content")
            if not isinstance(value, str):
                return False
            payload = json.dumps(value, ensure_ascii=False)
            program = (
                "import ast,json,sys\n"
                f"value=json.loads({payload!r})\n"
                "try:\n ast.parse(value)\nexcept (SyntaxError,ValueError,TypeError):\n sys.exit(2)\n"
            )
            checkout = self.pair.checkout("fixed").resolve()
            command = ["docker", "run", "--rm", "--network", self.pair.network_policy,
                       "--mount", f"type=bind,src={checkout},dst=/src,readonly", "-w", "/src",
                       self.pair.image_digest, "python", "-c", program]
            try:
                process = subprocess.run(command, capture_output=True, text=True,
                                         encoding="utf-8", errors="replace",
                                         timeout=self.pair.timeout + 15, check=False)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("INFRASTRUCTURE_ERROR:VALIDATOR_TIMEOUT") from exc
            if process.returncode == 2:
                return False
            if process.returncode != 0:
                raise RuntimeError("INFRASTRUCTURE_ERROR:VALIDATOR_CONTAINER_FAILED")
            return True
        raise RuntimeError(f"CONTRACT_ERROR:UNKNOWN_INPUT_VALIDATOR:{self.pair.input_validator}")

    def contract_trace(self) -> dict[str, object]:
        return {"target_callable": f"{self.pair.target_module}.{self.pair.target_callable}",
                "line_length": self.pair.line_length,
                "expected_exceptions": list(self.pair.expected_exceptions),
                "input_validator": self.pair.input_validator,
                "validator_runtime_image": self.pair.image_digest}
