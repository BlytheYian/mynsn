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
    operator_id: str = ""
    function_id: str = ""
    target_ast_node_type: str = ""
    target_source_span: tuple[int, int, int, int] = ()
    mapped_decision_id: str = ""
    mapped_condition_id: str = ""
    mapping_status: str = "UNMAPPED"
    mapping_reason: str = "not_mapped"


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


def map_mutant(mutant, decisions):
    """Exact structural matching; never use nearest-line fallback."""
    from dataclasses import replace
    matches = []
    for decision in decisions:
        for c in decision.condition_set.conditions:
            span = (c.source_start_line, c.source_start_column, c.source_end_line, c.source_end_column)
            if (c.function_id == mutant.function_id and span == mutant.target_source_span
                    and c.ast_node_type == mutant.target_ast_node_type
                    and c.normalized_expression == mutant.original_expression):
                matches.append((decision, c))
    if len(matches) != 1:
        return replace(mutant, mapping_status="AMBIGUOUS" if matches else "UNMAPPED",
                       mapping_reason="non_unique_match" if matches else "no_structural_match",
                       mapped_decision_id="", mapped_condition_id="")
    decision, condition = matches[0]
    return replace(mutant, mapped_decision_id=decision.node_id,
                   mapped_condition_id=condition.cond_id, mapping_status="MAPPED",
                   mapping_reason="function_span_type_expression_exact")


def build_predicate_registry(source, decisions, contract, limit, function_name):
    from .predicate_operators import PredicateOperatorRegistry
    import copy
    registry = PredicateOperatorRegistry()
    mutants, support = [], []
    for decision in decisions:
        for c in decision.condition_set.conditions:
            if c.function_id.split("/")[-1].split("@")[0] != function_name:
                continue
            operator, status = registry.resolve(c.ast_node, contract)
            support.append({"condition_id": c.cond_id, "decision_id": decision.node_id,
                            "expression": c.expression, "status": status,
                            "operator_id": operator.operator_id if operator else None})
            if status != "SUPPORTED":
                continue
            for replacement in operator.generate_mutants(c.ast_node):
                span = (c.source_start_line, c.source_start_column, c.source_end_line, c.source_end_column)
                class ReplaceNode(ast.NodeTransformer):
                    def visit(self, node):
                        ns = tuple(getattr(node, k, -1) for k in ("lineno", "col_offset", "end_lineno", "end_col_offset"))
                        if ns == span and type(node).__name__ == c.ast_node_type:
                            return ast.copy_location(copy.deepcopy(replacement), node)
                        return super().visit(node)
                tree = ReplaceNode().visit(ast.parse(source))
                ast.fix_missing_locations(tree)
                witnesses = operator.generate_witnesses(operator.build_target(c.ast_node, replacement, ()), contract)
                mutant = Mutant(f"M{len(mutants)+1}", operator.operator_id, c.source_start_line,
                                ast.unparse(tree), witnesses[0] if witnesses else None,
                                c.normalized_expression, ast.unparse(replacement),
                                operator.operator_id, c.function_id, c.ast_node_type, span)
                mutant = map_mutant(mutant, decisions)
                if mutant.mapping_status != "MAPPED":
                    support[-1]["status"] = "AMBIGUOUS_MAPPING" if mutant.mapping_status == "AMBIGUOUS" else "UNMAPPED"
                if len(mutants) < max(0, limit):
                    mutants.append(mutant)
    return mutants, support
