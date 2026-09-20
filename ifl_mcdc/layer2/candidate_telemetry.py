"""Append-only candidate telemetry that never participates in Loop B decisions."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


def canonical_input(value: dict[str, object]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=repr)


def candidate_hash(value: dict[str, object]) -> str:
    return hashlib.sha256(canonical_input(value).encode("utf-8")).hexdigest()


class CandidateTelemetry:
    def __init__(self, path: str, pair_id: str, seed: int) -> None:
        self.path = Path(path) if path else None
        self.pair_id = pair_id
        self.seed = seed

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def append(self, event: dict[str, object]) -> None:
        if self.path is None:
            return
        row = {"pair_id": self.pair_id, "seed": self.seed, **event}
        payload = json.dumps(row, ensure_ascii=False, sort_keys=True, default=repr)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(payload + "\n")
            stream.flush()
            os.fsync(stream.fileno())
