"""Reproducible guidance/held-out mutant split manifest."""
from __future__ import annotations

import hashlib
import json
import random
from dataclasses import asdict, dataclass

from ifl_mcdc.layer2.mutation_loop import Mutant


TOOL_VERSION = "ifl-mutants-v1"


@dataclass(frozen=True)
class MutantSplitManifest:
    source_hash: str
    tool_version: str
    seed: int
    split_rule: str
    guidance_mutant_ids: tuple[str, ...]
    heldout_mutant_ids: tuple[str, ...]
    mutants: tuple[dict[str, object], ...]

    def to_dict(self) -> dict[str, object]:
        row = asdict(self)
        row["guidance_mutant_ids"] = list(self.guidance_mutant_ids)
        row["heldout_mutant_ids"] = list(self.heldout_mutant_ids)
        row["mutants"] = list(self.mutants)
        payload = json.dumps(row, ensure_ascii=False, sort_keys=True, default=repr)
        row["manifest_id"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return row


def split_mutants(source: str, mutants: list[Mutant], guidance_count: int,
                  heldout_count: int, seed: int) -> tuple[list[Mutant], list[Mutant], MutantSplitManifest]:
    ordered = list(mutants)
    random.Random(seed).shuffle(ordered)
    guidance = ordered[:max(0, guidance_count)]
    heldout = ordered[max(0, guidance_count):max(0, guidance_count) + max(0, heldout_count)]
    manifest = MutantSplitManifest(
        source_hash=hashlib.sha256(source.encode("utf-8")).hexdigest(),
        tool_version=TOOL_VERSION,
        seed=seed,
        split_rule="seeded_shuffle_then_guidance_then_heldout",
        guidance_mutant_ids=tuple(item.mutant_id for item in guidance),
        heldout_mutant_ids=tuple(item.mutant_id for item in heldout),
        mutants=tuple({"mutant_id": item.mutant_id, "operator": item.operator,
                       "line_no": item.line_no, "boundary_case": item.boundary_case,
                       "original_expression": item.original_expression,
                       "mutated_expression": item.mutated_expression}
                      for item in mutants),
    )
    return guidance, heldout, manifest
