"""
AST 解析器：走訪 Python AST，識別所有決策節點並輸出 DecisionNode 清單。

TC-U-01: 基本 if 節點識別
TC-U-02: 巢狀 if 的兩層識別
TC-U-03: IfExp 行內三元表達式識別
TC-U-04: 語法錯誤原始碼的錯誤處理
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

from ifl_mcdc.exceptions import ASTParseError
from ifl_mcdc.layer1.coupling_graph import CouplingGraphBuilder
from ifl_mcdc.models.decision_node import AtomicCondition, ConditionSet, DecisionNode


@dataclass(frozen=True)
class OutputObligation:
    """A source-level output boundary, kept separate from MC/DC decisions."""

    obligation_id: str
    expression: str
    line_no: int
    location: str
    boundary_case: dict[str, object]
    path_case: dict[str, object]

    @property
    def test_case(self) -> dict[str, object]:
        return {**self.path_case, **self.boundary_case}

    def to_dict(self) -> dict[str, object]:
        return {"obligation_id": self.obligation_id, "expression": self.expression,
                "line_no": self.line_no, "location": self.location,
                "boundary_case": self.boundary_case, "path_case": self.path_case}


class ASTParser(ast.NodeVisitor):
    """走訪 Python AST，識別所有決策節點並輸出 DecisionNode 清單。

    繼承 ast.NodeVisitor —— 每遇到目標節點類型就觸發對應的 visit_X 方法。
    """

    DECISION_NODE_TYPES = ("If", "While", "Assert", "IfExp")

    def __init__(self) -> None:
        self._decision_nodes: list[DecisionNode] = []
        self._node_counter: int = 0
        self._source_lines: list[str] = []
        self.output_obligations: list[OutputObligation] = []
        self._condition_depth: int = 0  # 進入條件子樹時遞增，避免誤登記計算用 IfExp

    def parse_file(self, filepath: str | Path) -> list[DecisionNode]:
        """主要入口：解析原始碼檔案，回傳 DecisionNode 列表副本。

        Args:
            filepath: Python 原始碼檔案路徑。

        Returns:
            解析出的 DecisionNode 列表（副本）。

        Raises:
            ASTParseError: 語法錯誤時，訊息含行號。
        """
        source = Path(filepath).read_text(encoding="utf-8")
        return self.parse_source(source)

    def parse_source(self, source: str) -> list[DecisionNode]:
        """解析原始碼字串，回傳 DecisionNode 列表副本。

        Args:
            source: Python 原始碼字串。

        Returns:
            解析出的 DecisionNode 列表（副本）。

        Raises:
            ASTParseError: 語法錯誤時，訊息含行號。
        """
        self._decision_nodes = []
        self._node_counter = 0
        self._source_lines = source.splitlines()
        self.output_obligations = []
        self._condition_depth = 0
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            lineno = exc.lineno or 0
            raise ASTParseError(
                f"語法錯誤（第 {lineno} 行）：{exc.msg}"
            ) from exc
        self.output_obligations = _OutputBoundaryCollector().collect(tree)
        self.visit(tree)
        owners: dict[int, str] = {}
        paths: dict[int, str] = {}
        def index(node: ast.AST, owner: str = "<module>", path: str = "") -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = f"{owner}/{node.name}@{node.lineno}:{node.col_offset}"
            owners[id(node)] = owner
            paths[id(node)] = path
            for name, value in ast.iter_fields(node):
                if isinstance(value, ast.AST):
                    index(value, owner, f"{path}.{name}")
                elif isinstance(value, list):
                    for i, child in enumerate(value):
                        if isinstance(child, ast.AST):
                            index(child, owner, f"{path}.{name}[{i}]")
        index(tree)
        for decision in self._decision_nodes:
            for condition in decision.condition_set.conditions:
                node = condition.ast_node
                condition.function_id = owners[id(node)]
                condition.decision_id = decision.node_id
                condition.condition_id = condition.cond_id
                condition.parent_decision_id = decision.node_id
                condition.ast_node_type = type(node).__name__
                condition.normalized_expression = ast.unparse(node)
                condition.condition_path = paths[id(node)]
                for field, attr in (("source_start_line", "lineno"), ("source_start_column", "col_offset"),
                                    ("source_end_line", "end_lineno"), ("source_end_column", "end_col_offset")):
                    setattr(condition, field, getattr(node, attr, 0))
            nodes = [n for n in ast.walk(tree) if type(n).__name__ == decision.node_type
                     and getattr(n, "lineno", None) == decision.line_no
                     and hasattr(n, "test") and ast.unparse(n.test) == decision.expression_str]
            if len(nodes) == 1:
                node = nodes[0].test
                decision.function_id = owners[id(node)]
                decision.decision_id = decision.node_id
                decision.ast_node_type = type(node).__name__
                decision.normalized_expression = ast.unparse(node)
                decision.condition_path = paths[id(node)]
                for field, attr in (("source_start_line", "lineno"), ("source_start_column", "col_offset"),
                                    ("source_end_line", "end_lineno"), ("source_end_column", "end_col_offset")):
                    setattr(decision, field, getattr(node, attr, 0))
        return list(self._decision_nodes)

    def visit_If(self, node: ast.If) -> None:
        """處理 if 語句節點。"""
        self._register_decision(node, "If", node.test)
        # 條件子樹：IfExp 在此處是計算用的，不應登記為決策節點
        self._condition_depth += 1
        self.visit(node.test)
        self._condition_depth -= 1
        # body / orelse：可能含獨立 IfExp，深度維持原值
        for child in node.body:
            self.visit(child)
        for child in node.orelse:
            self.visit(child)

    def visit_While(self, node: ast.While) -> None:
        """處理 while 語句節點。"""
        self._register_decision(node, "While", node.test)
        self._condition_depth += 1
        self.visit(node.test)
        self._condition_depth -= 1
        for child in node.body:
            self.visit(child)
        for child in node.orelse:
            self.visit(child)

    def visit_Assert(self, node: ast.Assert) -> None:
        """處理 assert 語句節點。"""
        if node.test:
            self._register_decision(node, "Assert", node.test)
            self._condition_depth += 1
            self.visit(node.test)
            self._condition_depth -= 1

    def visit_IfExp(self, node: ast.IfExp) -> None:
        """處理三元表達式節點（x if cond else y）。

        只登記「語句層級」的 IfExp（賦值、回傳、函式引數等）。
        在 if/while/assert 條件子樹或另一個 IfExp 的 test 裡的 IfExp
        （例如 ALIM 查表 400 if x==0 else 500 ...）屬於計算輔助，不登記。
        """
        if self._condition_depth > 0:
            # 在條件子樹內：走訪 body/orelse（可能含獨立 IfExp），但不登記
            self._condition_depth += 1
            self.visit(node.test)
            self._condition_depth -= 1
            self.visit(node.body)
            self.visit(node.orelse)
            return

        self._register_decision(node, "IfExp", node.test)
        # IfExp 自身的 test 也是條件子樹
        self._condition_depth += 1
        self.visit(node.test)
        self._condition_depth -= 1
        # body / orelse 可能含獨立 IfExp
        self.visit(node.body)
        self.visit(node.orelse)

    def _register_decision(
        self, node: ast.AST, ntype: str, test_expr: ast.expr
    ) -> None:
        """登記一個決策節點。"""
        self._node_counter += 1
        node_id = f"D{self._node_counter}"
        line_no = getattr(node, "lineno", 0)
        expr_str = ast.unparse(test_expr)
        condition_set = self._decompose_conditions(node_id, test_expr)
        context = self._get_context(line_no)
        self._decision_nodes.append(
            DecisionNode(
                node_id=node_id,
                node_type=ntype,
                line_no=line_no,
                expression_str=expr_str,
                condition_set=condition_set,
                source_context=context,
            )
        )

    def _decompose_conditions(
        self, decision_id: str, node: ast.expr
    ) -> ConditionSet:
        """遞迴分解布林表達式，提取原子條件。

        規則：
        - BoolOp (and/or) → 遞迴進入 values 列表
        - UnaryOp (not)   → 遞迴進入 operand，標記 negated=True
        - Compare / Name / Call / Constant → 終止，此為原子條件
        """
        conditions: list[AtomicCondition] = []
        cond_counter = [0]

        def recurse(expr: ast.expr, negated: bool = False) -> None:
            if isinstance(expr, ast.BoolOp):
                for value in expr.values:
                    recurse(value, negated)
            elif isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
                recurse(expr.operand, not negated)
            else:
                cond_counter[0] += 1
                cond_id = f"{decision_id}.c{cond_counter[0]}"
                expr_str = ast.unparse(expr)
                var_names = [
                    n.id for n in ast.walk(expr) if isinstance(n, ast.Name)
                ]
                conditions.append(
                    AtomicCondition(
                        cond_id=cond_id,
                        expression=expr_str,
                        var_names=var_names,
                        negated=negated,
                        ast_node=expr,
                    )
                )

        recurse(node)
        coupling = CouplingGraphBuilder().build(decision_id, node, conditions)
        return ConditionSet(
            decision_id=decision_id,
            conditions=conditions,
            coupling_matrix=coupling,
        )

    def _get_context(self, line_no: int, radius: int = 2) -> str:
        """回傳 line_no 前後各 radius 行的原始碼片段。"""
        start = max(0, line_no - radius - 1)
        end = min(len(self._source_lines), line_no + radius)
        return "\n".join(self._source_lines[start:end])


class _OutputBoundaryCollector(ast.NodeVisitor):
    """Collect directly observable comparison boundaries and simple branch paths."""

    def __init__(self) -> None:
        self._path: list[dict[str, object]] = []
        self._items: list[OutputObligation] = []
        self._seen: set[tuple[int, str]] = set()

    def collect(self, tree: ast.AST) -> list[OutputObligation]:
        self.visit(tree)
        return self._items

    def visit_Module(self, node: ast.Module) -> None:
        self._visit_block(node.body)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_block(node.body)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_block(node.body)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_block(node.body)

    def visit_If(self, node: ast.If) -> None:
        body_case = _branch_case(node.test, True)
        self._path.append(body_case)
        self._visit_block(node.body)
        self._path.pop()
        else_case = _branch_case(node.test, False)
        self._path.append(else_case)
        self._visit_block(node.orelse)
        self._path.pop()

    def visit_Return(self, node: ast.Return) -> None:
        if node.value is not None:
            self._add(node.value, "return")
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._add(node.value, "assign")
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._add(node.value, "assign")
        self.generic_visit(node)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._add(node.test, "ifexp")
        self.generic_visit(node)

    def _add(self, expression: ast.expr, location: str) -> None:
        path_case: dict[str, object] = {}
        for item in self._path:
            path_case.update(item)
        for compare in (node for node in ast.walk(expression) if isinstance(node, ast.Compare)):
            boundary = _comparison_boundary(compare)
            if boundary is None:
                continue
            key = (compare.lineno, ast.unparse(compare))
            if key in self._seen:
                continue
            self._seen.add(key)
            self._items.append(OutputObligation(
                obligation_id=f"O{len(self._items) + 1}", expression=ast.unparse(compare),
                line_no=compare.lineno, location=location, boundary_case=boundary,
                path_case=dict(path_case),
            ))

    def _visit_block(self, statements: list[ast.stmt]) -> None:
        for index, statement in enumerate(statements):
            self.visit(statement)
            if (isinstance(statement, ast.If) and not statement.orelse
                    and statement.body and isinstance(statement.body[-1], (ast.Return, ast.Raise))):
                self._path.append(_branch_case(statement.test, False))
                self._visit_block(statements[index + 1:])
                self._path.pop()
                return


def _comparison_boundary(node: ast.Compare) -> dict[str, object] | None:
    if len(node.ops) != 1 or len(node.comparators) != 1:
        return None
    left, right = node.left, node.comparators[0]
    if isinstance(left, ast.Name) and isinstance(right, ast.Constant):
        return {left.id: right.value}
    if isinstance(right, ast.Name) and isinstance(left, ast.Constant):
        return {right.id: left.value}
    return None


def _branch_case(expression: ast.expr, wanted: bool) -> dict[str, object]:
    """Return one in-domain-near witness for a simple comparison branch."""
    if not isinstance(expression, ast.Compare) or len(expression.ops) != 1:
        return {}
    boundary = _comparison_boundary(expression)
    if boundary is None:
        return {}
    name, value = next(iter(boundary.items()))
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return {name: value} if wanted else {}
    op = expression.ops[0]
    if isinstance(expression.left, ast.Constant):
        op = {ast.Gt: ast.Lt, ast.GtE: ast.LtE, ast.Lt: ast.Gt, ast.LtE: ast.GtE}.get(type(op), type(op))()
    if isinstance(op, ast.Gt):
        return {name: value + 1 if wanted else value}
    if isinstance(op, ast.GtE):
        return {name: value if wanted else value - 1}
    if isinstance(op, ast.Lt):
        return {name: value - 1 if wanted else value}
    if isinstance(op, ast.LtE):
        return {name: value if wanted else value + 1}
    if isinstance(op, ast.Eq):
        return {name: value if wanted else value + 1}
    if isinstance(op, ast.NotEq):
        return {name: value + 1 if wanted else value}
    return {}
