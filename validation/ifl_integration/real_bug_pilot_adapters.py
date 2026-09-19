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
        return ("import json\nfrom black import lib2to3_parse\n"
                f"c=json.loads({payload!r})\nimport signal\nsignal.alarm({pair.timeout})\n"
                "v=lib2to3_parse(c['content'])\n"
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
