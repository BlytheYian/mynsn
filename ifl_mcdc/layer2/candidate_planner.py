"""Deterministic candidate ordering for the Loop B compensation phase."""
from __future__ import annotations

from collections.abc import Callable


class CandidatePlanner:
    """Merge source boundaries with a bounded fallback without accepting tests."""

    @staticmethod
    def guidance_candidates(
        baseline: list[dict[str, object]],
        boundary: dict[str, object] | None,
        budget: int,
        generate: Callable[[], dict[str, object]],
    ) -> list[tuple[dict[str, object], str]]:
        if budget <= 0:
            return []
        cases: list[tuple[dict[str, object], str]] = []
        if boundary:
            for entry in baseline:
                public = {key: value for key, value in entry.items() if not key.startswith("__")}
                for targeted in CandidatePlanner.mutation_targeted_cases(public, boundary):
                    cases.append((targeted, "predicate_xor_targeted"))
                    if len(cases) >= budget:
                        return cases
        while len(cases) < budget:
            cases.append((generate(), "random_fallback"))
        return cases

    @staticmethod
    def mutation_targeted_cases(template: dict[str, object],
                                boundary: dict[str, object]) -> list[dict[str, object]]:
        """Create operator-boundary witnesses before using unguided fallback."""
        field, value = next(iter(boundary.items()))
        values = [value]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            values = [value, value - 1, value + 1]
        return [{**template, field: item} for item in values]
