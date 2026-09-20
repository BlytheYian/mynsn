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
                    cases.append((targeted, "numeric_boundary_witness"))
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


    @staticmethod
    def typed_candidates(baseline, mutant, contract, budget):
        import ast
        from itertools import product
        from .predicate_operators import PredicateOperatorRegistry
        node = ast.parse(mutant.original_expression, mode="eval").body
        operator, status = PredicateOperatorRegistry().resolve(node, contract)
        if status != "SUPPORTED" or budget <= 0:
            return []
        target = operator.build_target(node, ast.parse(mutant.mutated_expression, mode="eval").body, ())
        witnesses = operator.generate_witnesses(target, contract)
        templates = [{k:v for k,v in case.items() if not k.startswith("__")} for case in baseline]
        # Contract-only templates allow masked or unreached predicates to become observable.
        names = list(contract.types)
        for values in product(*(contract.samples(name) for name in names)):
            templates.append(dict(zip(names, values)))
            if len(templates) >= budget + len(baseline):
                break
        cases, seen = [], set()
        import json
        for template in templates:
            for witness in witnesses:
                case = {**template, **witness}
                key = json.dumps(case, sort_keys=True)
                if key not in seen:
                    seen.add(key)
                    cases.append((case, operator.operator_id))
                    if len(cases) >= budget:
                        return cases
        return cases
