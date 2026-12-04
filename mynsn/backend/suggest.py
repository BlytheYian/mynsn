"""輕量原始碼分析：偵測函式、推斷參數型別、建議測試值域。

純 stdlib ast 實作，不 import ifl_mcdc——所有真正的測試生成／覆蓋率計算一律
呼叫既有的 ifl_api，這裡只負責幫新手使用者把表單先填好，減少手動輸入。
"""
from __future__ import annotations

import ast


def list_functions(source_code: str) -> list[str]:
    """回傳原始碼中所有頂層函式名稱（依出現順序）。"""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return []
    return [node.name for node in tree.body if isinstance(node, ast.FunctionDef)]


def _bool_context_names(func_node: ast.FunctionDef) -> set[str]:
    """收集在布林語境（if/while/assert 的條件、not、and/or 運算元）中「直接」出現、
    沒有被比較運算式包住的變數名——這些多半是布林旗標而非數值。"""
    names: set[str] = set()

    def walk_bool_expr(node: ast.expr) -> None:
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            walk_bool_expr(node.operand)
        elif isinstance(node, ast.BoolOp):
            for v in node.values:
                walk_bool_expr(v)

    for node in ast.walk(func_node):
        if isinstance(node, (ast.If, ast.While, ast.Assert, ast.IfExp)):
            walk_bool_expr(node.test)
    return names


def _condition_var_names(func_node: ast.FunctionDef) -> set[str]:
    """收集函式內所有 if 判斷式用到的變數名稱，不管是不是函式簽名宣告的參數——
    用來抓出簽名沒宣告、但條件式裡直接用到的自由變數（例如函式外部定義的常數，
    透過閉包／全域查找被引用）。這裡刻意跟後端引擎自己解析決策節點的邏輯一致
    （引擎收集的也是條件式裡出現的所有 Name，同樣不分是不是形式參數），這樣
    畫面上列出來的變數才會跟引擎實際判斷「這個決策需要哪些變數」一致。"""
    names: set[str] = set()
    for node in ast.walk(func_node):
        if isinstance(node, ast.If):
            for n in ast.walk(node.test):
                if isinstance(n, ast.Name):
                    names.add(n.id)
    return names


def infer_param_types(source_code: str, func_name: str) -> dict[str, str]:
    """優先用型別註解；沒有註解時，若變數只在布林語境中被直接使用（未經比較），
    推斷為 bool，否則預設 int。除了函式簽名宣告的參數，也會一併列出條件式裡
    用到、但簽名沒宣告的自由變數（順序排在宣告參數後面）。"""
    result: dict[str, str] = {}
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return result
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            bool_names = _bool_context_names(node)
            declared = {arg.arg for arg in node.args.args}
            for arg in node.args.args:
                ann = arg.annotation
                if isinstance(ann, ast.Name) and ann.id.lower() in ("int", "bool", "float"):
                    result[arg.arg] = ann.id.lower()
                elif arg.arg in bool_names:
                    result[arg.arg] = "bool"
                else:
                    result[arg.arg] = "int"
            free_names = sorted(_condition_var_names(node) - declared)
            for name in free_names:
                result[name] = "bool" if name in bool_names else "int"
            break
    return result


def list_free_vars(source_code: str, func_name: str) -> list[str]:
    """列出條件式裡用到、但函式簽名沒有宣告的自由變數名稱（跟 infer_param_types
    找到的是同一組規則，這裡只回傳「不是正式參數」的那部分，給前端顯示風險提示
    用——引擎實際呼叫函式時只會傳入正式參數，這些自由變數就算在畫面上設定了
    型別／範圍，函式本身如果不接受同名參數，執行時仍可能出錯。"""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            declared = {arg.arg for arg in node.args.args}
            return sorted(_condition_var_names(node) - declared)
    return []


def function_line_ranges(source_code: str) -> dict[str, tuple[int, int]]:
    """頂層函式的行範圍（1 起算，含裝飾器），用來把引擎回報的判斷式行號分配給各函式。"""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return {}
    ranges: dict[str, tuple[int, int]] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            start = min([node.lineno] + [d.lineno for d in node.decorator_list])
            ranges[node.name] = (start, node.end_lineno or node.lineno)
    return ranges


def count_conditions_by_function(source_code: str) -> dict[str, tuple[int, int]]:
    """引擎連不上時的備案：自己數每個頂層函式的（判斷式數, 原子條件數）。

    規則照引擎 ifl_mcdc.layer1.ast_parser：if／while／assert 的條件，加上不在條件
    子樹裡的三元運算式各算一個判斷式；條件依 and／or／not 拆到底，剩下的每一塊
    算一個原子條件。"""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return {}

    def leaves(expr: ast.expr) -> int:
        if isinstance(expr, ast.BoolOp):
            return sum(leaves(v) for v in expr.values)
        if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
            return leaves(expr.operand)
        return 1

    result: dict[str, tuple[int, int]] = {}
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        counts = [0, 0]

        def visit(node: ast.AST, in_condition: bool) -> None:
            test = None
            if isinstance(node, (ast.If, ast.While, ast.Assert)) or (
                isinstance(node, ast.IfExp) and not in_condition
            ):
                test = node.test
                counts[0] += 1
                counts[1] += leaves(test)
            for child in ast.iter_child_nodes(node):
                visit(child, in_condition or child is test)

        visit(fn, False)
        result[fn.name] = (counts[0], counts[1])
    return result


def build_signature(func_name: str, param_types: dict[str, str]) -> str:
    params = ", ".join(f"{name}: {typ}" for name, typ in param_types.items())
    return f"{func_name}({params})"


def extract_function_source(source_code: str, func_name: str) -> str | None:
    """取出單一函式定義的原始碼片段（不含裝飾器），前面補空行讓行號跟原始檔案一致。

    MC/DC 是針對單一函式做覆蓋率分析——如果把整個多函式檔案原封不動丟給引擎，
    引擎解析出的決策節點會涵蓋檔案裡「所有」函式，但測試執行時只會呼叫目標函式，
    導致其他函式的條件永遠測不到、覆蓋率被拉低甚至跑到迭代上限都無法收斂。
    所以送進引擎前一定要先切出目標函式本身。

    切出來的片段若照原樣（從函式本身第一行開始）送給引擎重新 ast.parse，
    def 那行會變成新檔案的第 1 行，跟原始檔案裡的實際行號完全對不上——引擎
    回報的 line_no 全部是相對「切出來的片段」，但前端顯示的是完整原始碼，
    函式前面若有 docstring／import／其他函式，插樁標記、執行行號高亮就會
    畫到錯的行。在前面補上等量空行，讓切出來的片段重新解析後行號跟原始檔案
    完全一致，不需要在其他地方另外追蹤、換算 offset。
    """
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return None
    target = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == func_name), None
    )
    if target is None or ast.get_source_segment(source_code, target) is None:
        return None

    # 條件式用到的非參數名稱（例如模組層級的 LIMIT，或根本沒定義的 a）也要能測：
    # 引擎執行每個案例時，會把這類名稱「覆寫成模組屬性」來套用這次的測試值，
    # 但前提是模組裡本來就有這個屬性（見 orchestrator._run_test 的 hasattr 判斷）。
    # 所以：
    #   1. 保留模組層級的 import／指定式（原本行號原位保留，其他行留白）
    #   2. 條件式用到、但模組裡完全沒定義的名稱，在最後補一行佔位 `名稱 = None`
    # 其他函式／類別仍然不帶進去，避免它們的判斷式被算進這個函式的 MC/DC。
    lines = source_code.splitlines()
    keep = [False] * len(lines)

    def mark(node: ast.stmt) -> None:
        for i in range(node.lineno - 1, (node.end_lineno or node.lineno)):
            if 0 <= i < len(keep):
                keep[i] = True

    defined: set[str] = set()
    for node in tree.body:
        if node is target:
            mark(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            mark(node)
            defined.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and not any(
            isinstance(n, (ast.IfExp, ast.BoolOp, ast.Call, ast.Lambda)) for n in ast.walk(node)
        ):
            mark(node)
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                defined.update(n.id for n in ast.walk(t) if isinstance(n, ast.Name))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)  # 不帶進去，但也不能用 None 蓋掉它的名字
    body = "\n".join(line if keep[i] else "" for i, line in enumerate(lines)).rstrip()

    import builtins
    declared = {a.arg for a in target.args.posonlyargs + target.args.args + target.args.kwonlyargs}
    local_names = {
        n.id for n in ast.walk(target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    }
    missing = sorted(
        name for name in _condition_var_names(target)
        if name not in declared and name not in defined and name not in local_names
        and not hasattr(builtins, name)
    )
    if missing:
        body += "\n\n" + "\n".join(f"{name} = None  # 測試時由引擎套用測試值" for name in missing)
    return body


def suggest_bounds(source_code: str, domain_types: dict[str, str]) -> dict[str, list[int]]:
    """從比較運算式的門檻值推斷合理值域；找不到門檻時用變數名稱關鍵字猜測。"""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return {}

    thresholds: dict[str, list[float]] = {}

    class _Visitor(ast.NodeVisitor):
        def visit_Compare(self, node: ast.Compare) -> None:
            if isinstance(node.left, ast.Name):
                name = node.left.id
                for val in node.comparators:
                    if isinstance(val, ast.Constant) and isinstance(val.value, (int, float)):
                        thresholds.setdefault(name, []).append(float(val.value))
            for val in node.comparators:
                if (
                    isinstance(val, ast.Name)
                    and isinstance(node.left, ast.Constant)
                    and isinstance(node.left.value, (int, float))
                ):
                    thresholds.setdefault(val.id, []).append(float(node.left.value))
            self.generic_visit(node)

    _Visitor().visit(tree)

    bounds: dict[str, list[int]] = {}
    for name, typ in domain_types.items():
        if typ == "bool":
            continue
        vals = thresholds.get(name, [])
        if not vals:
            nl = name.lower()
            if any(k in nl for k in ("age", "yr")):
                bounds[name] = [0, 130]
            elif any(k in nl for k in ("day", "time")):
                bounds[name] = [0, 3650]
            elif any(k in nl for k in ("alt", "sep", "altitude")):
                bounds[name] = [0, 10000]
            elif any(k in nl for k in ("rate", "speed")):
                bounds[name] = [-1000, 1000]
            else:
                bounds[name] = [0, 100]
        else:
            lo_t, hi_t = min(vals), max(vals)
            lo = max(0, int(lo_t * 0.5)) if lo_t > 0 else int(lo_t * 1.5)
            hi = int(hi_t * 1.5)
            bounds[name] = [lo, hi]
    return bounds
