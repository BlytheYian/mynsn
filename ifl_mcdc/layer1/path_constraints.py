"""結構化路徑約束：從語法樹算出「要走到某個決策節點，前面哪些決策必須成立／不成立」。

preceding_direction 的舊模式都是用猜的：
  - "sequential"：前面的決策一律要不成立（適合 if-return、else 結構）
  - "none"：最外層要成立，再依失敗次數輪流試內層成立／不成立（適合 tcas_sir 這種巢狀）
同一個函式混了不同結構時，兩者都會有一部分猜錯。"structural" 改成直接看程式結構：

  目標在某決策的 if 區塊裡            → 該決策要成立
  目標在某決策的 else／elif 裡         → 該決策要不成立
  目標在某決策之後，且它成立時一定 return → 該決策要不成立（不成立時一定 return 則反之）
  目標在某決策之後，但兩邊都不一定 return → 不限制
  assert 之後                         → 該 assert 要成立

不處理的情況一律退回「不限制」（由引擎自己試）：只有部分分支會 return、迴圈次數相關、
try/except 裡的例外路徑等。
"""
from __future__ import annotations

import ast

from ifl_mcdc.models.decision_node import DecisionNode

Path = list[tuple[DecisionNode, bool]]


def _terminates(stmts: list[ast.stmt]) -> bool:
    """這段敘述是否一定以 return／raise 結束（兩個分支都 return 的 if 也算）。"""
    if not stmts:
        return False
    last = stmts[-1]
    if isinstance(last, (ast.Return, ast.Raise)):
        return True
    if isinstance(last, ast.If):
        return _terminates(last.body) and _terminates(last.orelse)
    return False


def structural_paths(
    source: str, decision_nodes: list[DecisionNode]
) -> dict[str, tuple[list[DecisionNode], list[DecisionNode]]]:
    """回傳 node_id → (必須成立的決策, 必須不成立的決策)。找不到位置的決策不在結果裡（＝不限制）。"""
    tree = ast.parse(source)
    # 跟 ProbeInjector 一樣以行號對應，同一行有多個決策時先登記者為準
    by_line: dict[int, DecisionNode] = {}
    for dn in decision_nodes:
        by_line.setdefault(dn.line_no, dn)
    # 寫在算式裡的決策（三元運算式等）：路徑就是它所在那句敘述的路徑
    inline = [dn for dn in decision_nodes if dn.node_type not in ("If", "While", "Assert")]
    result: dict[str, Path] = {}

    def stmt_decision(node: ast.stmt) -> DecisionNode | None:
        dn = by_line.get(node.lineno)
        return dn if dn is not None and dn.node_type == type(node).__name__ else None

    def assign_inline(node: ast.AST, path: Path) -> None:
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", start)
        if start is None:
            return
        for dn in inline:
            if dn.node_id not in result and start <= dn.line_no <= end:
                result[dn.node_id] = list(path)

    def visit(stmts: list[ast.stmt], path: Path) -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(node.body, [])
                continue
            if isinstance(node, ast.If):
                dn = stmt_decision(node)
                assign_inline(node.test, path)
                if dn is not None:
                    result.setdefault(dn.node_id, list(path))
                true_path = path + [(dn, True)] if dn is not None else path
                false_path = path + [(dn, False)] if dn is not None else path
                visit(node.body, true_path)
                visit(node.orelse, false_path)
                body_ends, else_ends = _terminates(node.body), _terminates(node.orelse)
                if body_ends and else_ends:
                    return  # 後面的敘述走不到
                if dn is not None and body_ends:
                    path = false_path
                elif dn is not None and else_ends:
                    path = true_path
                continue
            if isinstance(node, ast.While):
                dn = stmt_decision(node)
                assign_inline(node.test, path)
                if dn is not None:
                    result.setdefault(dn.node_id, list(path))
                visit(node.body, path + [(dn, True)] if dn is not None else path)
                visit(node.orelse, path)
                continue
            if isinstance(node, (ast.For, ast.AsyncFor)):
                assign_inline(node.iter, path)
                visit(node.body, path)
                visit(node.orelse, path)
                continue
            if isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    assign_inline(item.context_expr, path)
                visit(node.body, path)
                continue
            if isinstance(node, ast.Try):
                visit(node.body, path)
                for handler in node.handlers:
                    visit(handler.body, path)
                visit(node.orelse, path)
                visit(node.finalbody, path)
                continue
            # 一般敘述
            assign_inline(node, path)
            if isinstance(node, ast.Assert):
                dn = stmt_decision(node)
                if dn is not None:
                    result.setdefault(dn.node_id, list(path))
                    path = path + [(dn, True)]  # assert 失敗會丟例外，後面要走到就得成立
            if isinstance(node, (ast.Return, ast.Raise)):
                return

    visit(tree.body, [])
    return {
        node_id: ([dn for dn, want in path if want], [dn for dn, want in path if not want])
        for node_id, path in result.items()
    }
