"""Small, deterministic mutation set used by the IFL enhancement loop."""
from __future__ import annotations

import ast
from dataclasses import dataclass


@dataclass(frozen=True)
class Mutant:
    mutant_id: str
    operator: str
    line_no: int
    source: str
    boundary_case: dict[str, object] | None = None
    original_expression: str = ""
    mutated_expression: str = ""


_COMPARE_SWAPS = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
}


def build_mutants(source: str, limit: int) -> list[Mutant]:
    """Return at most ``limit`` one-operator mutants in source order."""
    tree = ast.parse(source)
    targets: list[tuple[str, int, dict[str, object] | None, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for index, op in enumerate(node.ops):
                replacement = _COMPARE_SWAPS.get(type(op))
                if replacement:
                    boundary = None
                    if isinstance(node.left, ast.Name) and isinstance(node.comparators[index], ast.Constant):
                        boundary = {node.left.id: node.comparators[index].value}
                    targets.append((f"{type(op).__name__}_to_{replacement.__name__}",
                                    node.lineno, boundary, ast.unparse(node)))
        elif isinstance(node, ast.BoolOp):
            replacement = ast.Or if isinstance(node.op, ast.And) else ast.And
            targets.append((f"{type(node.op).__name__}_to_{replacement.__name__}",
                            node.lineno, None, ast.unparse(node)))
    targets.sort(key=lambda item: item[1])

    mutants: list[Mutant] = []
    for number, (operator, line_no, boundary_case, original_expression) in enumerate(targets[:limit], start=1):
        mutated = ast.parse(source)
        candidates: list[tuple[ast.AST, int | None]] = []
        for node in ast.walk(mutated):
            if isinstance(node, ast.Compare):
                candidates.extend((node, index) for index, op in enumerate(node.ops) if type(op) in _COMPARE_SWAPS)
            elif isinstance(node, ast.BoolOp):
                candidates.append((node, None))
        candidates.sort(key=lambda item: item[0].lineno)
        node, index = candidates[number - 1]
        if isinstance(node, ast.Compare):
            node.ops[index] = _COMPARE_SWAPS[type(node.ops[index])]()
        else:
            node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        mutated_expression = ast.unparse(node)
        ast.fix_missing_locations(mutated)
        mutants.append(Mutant(f"M{number}", operator, line_no, ast.unparse(mutated),
                              boundary_case, original_expression, mutated_expression))
    return mutants
