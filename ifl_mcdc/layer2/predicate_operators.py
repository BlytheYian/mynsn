"""Bounded, typed predicate operators. No arbitrary calls or object construction."""
from __future__ import annotations
import ast
import copy
from dataclasses import dataclass, field
from typing import Protocol

@dataclass
class InputContract:
    types: dict[str, str]
    values: dict[str, list[object]] = field(default_factory=dict)
    bounds: dict[str, list[int]] = field(default_factory=dict)

    def valid(self, case: dict) -> bool:
        if set(case) != set(self.types):
            return False
        for name, kind in self.types.items():
            value = case[name]
            if name in self.values:
                if not any(type(value) is type(v) and value == v for v in self.values[name]):
                    return False
            elif kind == "int":
                if type(value) is not int:
                    return False
            elif kind == "bool":
                if type(value) is not bool:
                    return False
            elif kind == "str":
                if type(value) is not str:
                    return False
            elif kind == "optional_str":
                if value is not None and type(value) is not str:
                    return False
            else:
                return False
            if name in self.bounds and type(value) is int:
                lo, hi = self.bounds[name]
                if not lo <= value <= hi:
                    return False
        return True

    def samples(self, name: str) -> list[object]:
        if name in self.values:
            return list(self.values[name])
        kind = self.types.get(name)
        if kind == "int":
            return [self.bounds.get(name, [0, 1])[0]]
        return {"bool": [False, True], "str": ["", "a"],
                "optional_str": [None, "", "a"]}.get(kind, [])

@dataclass(frozen=True)
class MutationTarget:
    original: ast.expr
    mutated: ast.expr
    path_context: tuple = ()

class PredicateMutationOperator(Protocol):
    operator_id: str
    def supports(self, condition_ast: ast.expr, input_contract: InputContract) -> bool: ...
    def generate_mutants(self, condition_ast: ast.expr) -> list[ast.expr]: ...
    def build_target(self, original: ast.expr, mutant: ast.expr, path_context: tuple) -> MutationTarget: ...
    def generate_witnesses(self, target: MutationTarget, input_contract: InputContract) -> list[dict]: ...

class BaseOperator:
    def supports(self, node, contract):
        return self.recognizes(node) and self.contract_status(node, contract) == "SUPPORTED"
    def build_target(self, original, mutant, path_context=()):
        return MutationTarget(original, mutant, tuple(path_context))

class NumericComparisonOperator(BaseOperator):
    operator_id = "numeric_boundary_witness"
    swaps = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE,
             ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq}
    def recognizes(self, n):
        return (isinstance(n, ast.Compare) and len(n.ops) == 1 and type(n.ops[0]) in self.swaps)
    def contract_status(self, n, c):
        if not (isinstance(n.left, ast.Name) and isinstance(n.comparators[0], ast.Constant)):
            return "UNSUPPORTED_INPUT_DOMAIN"
        return ("SUPPORTED" if c.types.get(n.left.id) in {"int", "bool"}
                and type(n.comparators[0].value) in {int, bool} else "UNSUPPORTED_INPUT_DOMAIN")
    def generate_mutants(self, n):
        mutated = copy.deepcopy(n)
        mutated.ops[0] = self.swaps[type(n.ops[0])]()
        return [mutated]
    def generate_witnesses(self, target, c):
        n = target.original
        value = n.comparators[0].value
        values = [value, value - 1, value + 1] if type(value) is int else [False, True]
        return [{n.left.id: v} for v in values]

class OptionalIdentityOperator(BaseOperator):
    operator_id = "optional_identity_witness"
    def recognizes(self, n):
        return (isinstance(n, ast.Compare) and len(n.ops) == 1
                and isinstance(n.ops[0], (ast.Is, ast.IsNot))
                and isinstance(n.comparators[0], ast.Constant) and n.comparators[0].value is None)
    def contract_status(self, n, c):
        if not isinstance(n.left, ast.Name):
            return "UNSUPPORTED_INPUT_CONSTRUCTION"
        values = c.samples(n.left.id)
        return ("SUPPORTED" if None in values and any(v is not None for v in values)
                else "UNSUPPORTED_INPUT_CONSTRUCTION")
    def generate_mutants(self, n):
        m = copy.deepcopy(n)
        m.ops[0] = ast.IsNot() if isinstance(n.ops[0], ast.Is) else ast.Is()
        return [m]
    def generate_witnesses(self, target, c):
        name = target.original.left.id
        return [{name: v} for v in c.samples(name)]

class StringPrefixOperator(BaseOperator):
    operator_id = "string_prefix_witness"
    def recognizes(self, n):
        return (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "startswith")
    def prefix(self, n, c):
        if len(n.args) != 1 or n.keywords:
            return None
        arg = n.args[0]
        if isinstance(arg, ast.Constant) and type(arg.value) is str:
            return arg.value
        if isinstance(arg, ast.Name):
            values = c.values.get(arg.id, [])
            if len(values) == 1 and type(values[0]) is str:
                return values[0]
        return None
    def contract_status(self, n, c):
        return ("SUPPORTED" if isinstance(n.func.value, ast.Name)
                and c.types.get(n.func.value.id) == "str" and self.prefix(n, c) is not None
                else "UNSUPPORTED_STRING_PREFIX_CONTRACT")
    def generate_mutants(self, n):
        return [ast.copy_location(ast.UnaryOp(op=ast.Not(), operand=copy.deepcopy(n)), n)]
    def generate_witnesses(self, target, c):
        n = target.original
        prefix = self.prefix(n, c)
        name = n.func.value.id
        alternatives = [prefix, prefix + "a", ("b" if prefix.startswith("a") else "a") + prefix[1:], prefix[:-1], ""]
        alternatives += [v for v in c.samples(name) if type(v) is str]
        return [{name: v} for v in dict.fromkeys(alternatives)]

class PredicateOperatorRegistry:
    def __init__(self, operators=None):
        self.operators = operators or [NumericComparisonOperator(), OptionalIdentityOperator(), StringPrefixOperator()]
    def resolve(self, node, contract):
        for operator in self.operators:
            if operator.recognizes(node):
                return operator, operator.contract_status(node, contract)
        return None, "UNSUPPORTED_PREDICATE"
