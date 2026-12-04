"""規格判斷（spec oracle）：用需求的條件式算出每個測試案例「應該」得到的結果，
再跟程式實際執行的輸出比對。

需求來源是 parse-requirements 解析出的行為需求（category == "behavior"）：
  logic    —— 條件式樹（ATOM／AND／OR／NOT／OTHERWISE），由 AI 從需求文字整理
  expected —— 條件成立時函式應回傳的值（True／False／數字／字串），同樣由 AI 從文字整理

判定結果：
  pass        —— 有需求涵蓋，實際輸出等於預期
  fail        —— 有需求涵蓋，實際輸出（或例外）跟預期不同 → 程式可能不符合需求
  conflict    —— 同一組輸入同時落入多條預期結果不同的需求 → 需求本身互相矛盾
  unspecified —— 沒有任何（有預期結果的）需求涵蓋這組輸入 → 需求缺口

條件式是 AI 寫的，不一定能直接執行：normalize_logic 先把常見寫法（=、true、AND…）
轉成 Python 語法，再用 AST 白名單檢查——只允許已知參數、常數、比較／邏輯／算術運算，
所以 eval 時不會碰到函式呼叫、屬性存取之類的東西。

受測程式則在獨立的子行程裡執行（有逾時），跟核心引擎一樣會真的跑使用者的程式碼。
"""
from __future__ import annotations

import ast
import json
import math
import re
import subprocess
import sys
from typing import Any

_ALLOWED_NODES = (
    ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub, ast.UAdd,
    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.Name, ast.Load, ast.Constant,
    ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.FloorDiv,
)

_RUN_TIMEOUT_SECONDS = 15

# 子行程：讀 stdin 的 {source, func_name, cases}，逐一呼叫，輸出每個案例的結果
_RUNNER = r"""
import inspect, json, sys
payload = json.loads(sys.stdin.read())
ns = {"__name__": "__spec_oracle__"}
out = []
try:
    exec(compile(payload["source"], "<target>", "exec"), ns)
    fn = ns[payload["func_name"]]
except Exception as exc:
    print(json.dumps({"load_error": f"{type(exc).__name__}: {exc}"}))
    sys.exit(0)
sig = set(inspect.signature(fn).parameters)
for case in payload["cases"]:
    try:
        # 函式簽名沒有的名稱（條件式用到的模組層級變數）跟引擎一樣覆寫成全域變數
        for k, v in case.items():
            if k not in sig:
                ns[k] = v
        value = fn(**{k: v for k, v in case.items() if k in sig})
        try:
            json.dumps(value)
            out.append({"ok": True, "value": value})
        except (TypeError, ValueError):
            out.append({"ok": True, "value": repr(value), "repr": True})
    except Exception as exc:
        out.append({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
print(json.dumps({"results": out}))
"""


# ── 條件式整理與檢查 ─────────────────────────────────────────────────────────

def _atom_to_python(text: str) -> str:
    s = str(text).strip()
    for src, dst in (("≥", ">="), ("≤", "<="), ("≠", "!="), ("&&", " and "), ("||", " or ")):
        s = s.replace(src, dst)
    s = re.sub(r"(?<![<>=!])=(?!=)", "==", s)          # 單一個 = 是比較，不是指定
    s = re.sub(r"\btrue\b", "True", s, flags=re.IGNORECASE)
    s = re.sub(r"\bfalse\b", "False", s, flags=re.IGNORECASE)
    s = re.sub(r"\bAND\b", "and", s)
    s = re.sub(r"\bOR\b", "or", s)
    s = re.sub(r"\bNOT\b", "not", s)
    return s


def _check_expression(expr: str, params: set[str]) -> str | None:
    """回傳錯誤訊息；None 表示可以安全執行。"""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return f"「{expr}」不是有效的條件式"
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            return f"「{expr}」用到不支援的寫法"
        if isinstance(node, ast.Name) and node.id not in params:
            return f"「{expr}」用到未知的參數 {node.id}"
        if isinstance(node, ast.Constant) and not isinstance(node.value, (bool, int, float, str, type(None))):
            return f"「{expr}」用到不支援的常數"
    return None


def normalize_logic(logic: Any, params: set[str]) -> tuple[str | None, str | None, bool]:
    """把條件式樹轉成單一 Python 運算式。

    回傳 (expression, error, is_otherwise)：
      is_otherwise=True 表示「其他情況」規則（沒有其他需求涵蓋時才適用）。
    """
    if logic is None:
        return None, "沒有條件式", False
    if isinstance(logic, str):
        logic = {"operator": "ATOM", "expression": logic}
    if not isinstance(logic, dict):
        return None, "條件式格式不正確", False

    op = str(logic.get("operator", "")).upper()
    if op in ("OTHERWISE", "ELSE", "DEFAULT"):
        return None, None, True

    def build(node: Any) -> str:
        if isinstance(node, str):
            expr = _atom_to_python(node)
            err = _check_expression(expr, params)
            if err:
                raise ValueError(err)
            return f"({expr})"
        if not isinstance(node, dict):
            raise ValueError("條件式格式不正確")
        node_op = str(node.get("operator", "")).upper()
        if node_op == "ATOM":
            return build(str(node.get("expression", "")))
        operands = node.get("operands") or []
        if node_op == "NOT":
            if len(operands) != 1:
                raise ValueError("NOT 只能有一個運算元")
            return f"(not {build(operands[0])})"
        if node_op in ("AND", "OR"):
            if not operands:
                raise ValueError(f"{node_op} 沒有運算元")
            joiner = " and " if node_op == "AND" else " or "
            return "(" + joiner.join(build(o) for o in operands) + ")"
        raise ValueError(f"不支援的運算子 {node_op or '（空白）'}")

    try:
        return build(logic), None, False
    except ValueError as exc:
        return None, str(exc), False


def function_params(source_code: str, func_name: str) -> list[str]:
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            args = node.args
            return [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
    return []


def prepare_requirements(
    requirements: list[dict[str, Any]], params: set[str]
) -> list[dict[str, Any]]:
    """替每條行為需求補上 condition／logic_error／is_otherwise（不改動原始欄位）。"""
    out = []
    for req in requirements:
        item = dict(req)
        if item.get("category") == "behavior":
            expr, err, otherwise = normalize_logic(item.get("logic"), params)
            item["condition"] = expr
            item["logic_error"] = err if not otherwise else None
            item["is_otherwise"] = otherwise
        out.append(item)
    return out


# ── 判定 ─────────────────────────────────────────────────────────────────────

def _values_equal(actual: Any, expected: Any) -> bool:
    # 布林與 0／1 視為相同（例如需求說 True、程式回傳 1）；其他型別不混用
    if isinstance(expected, bool):
        return isinstance(actual, (bool, int, float)) and actual in (0, 1) and bool(actual) == expected
    if isinstance(actual, bool):
        return isinstance(expected, (int, float)) and expected in (0, 1) and bool(expected) == actual
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return math.isclose(float(actual), float(expected), rel_tol=1e-9, abs_tol=1e-9)
    return actual == expected


def _eval_condition(expr: str, case: dict[str, Any]) -> bool | None:
    try:
        return bool(eval(expr, {"__builtins__": {}}, dict(case)))  # noqa: S307 — 已通過 AST 白名單
    except Exception:  # noqa: BLE001 — 例如參數缺漏、除以零：視為這條需求無法判定
        return None


def _run_cases(source_code: str, func_name: str, cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not cases:
        return []
    payload = json.dumps({"source": source_code, "func_name": func_name, "cases": cases})
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _RUNNER],
            input=payload, capture_output=True, text=True, encoding="utf-8",
            timeout=_RUN_TIMEOUT_SECONDS,
        )
        data = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
    except subprocess.TimeoutExpired:
        return [{"ok": False, "error": "執行逾時"} for _ in cases]
    except (ValueError, IndexError):
        return [{"ok": False, "error": "無法取得執行結果"} for _ in cases]
    if "load_error" in data:
        return [{"ok": False, "error": f"程式載入失敗：{data['load_error']}"} for _ in cases]
    results = data.get("results") or []
    if len(results) != len(cases):
        return [{"ok": False, "error": "無法取得執行結果"} for _ in cases]
    return results


def _judge(case: dict[str, Any], run: dict[str, Any], reqs: list[dict[str, Any]]) -> dict[str, Any]:
    actual = run.get("value") if run.get("ok") else None
    base = {
        "actual": actual,
        "actual_error": None if run.get("ok") else run.get("error"),
    }
    usable = [r for r in reqs if r.get("expected") is not None]
    applicable = [r for r in usable if r.get("condition") and _eval_condition(r["condition"], case)]
    if not applicable:
        applicable = [r for r in usable if r.get("is_otherwise")]
    if not applicable:
        return {**base, "verdict": "unspecified", "requirement_ids": [], "expected": None}

    ids = [r.get("id") for r in applicable]
    expected_values = []
    for r in applicable:
        if not any(_values_equal(r["expected"], v) for v in expected_values):
            expected_values.append(r["expected"])
    if len(expected_values) > 1:
        return {**base, "verdict": "conflict", "requirement_ids": ids, "expected": expected_values}

    expected = expected_values[0]
    ok = run.get("ok") and _values_equal(actual, expected)
    return {**base, "verdict": "pass" if ok else "fail", "requirement_ids": ids, "expected": expected}


def evaluate_run(
    source_code: str,
    func_name: str,
    requirements: list[dict[str, Any]],
    raw: dict[str, Any],
) -> dict[str, Any] | None:
    """對一次執行結果做規格判斷。沒有任何可用的行為需求時回傳 None。

    回傳：
      cases   —— 跟 raw["test_suite"] 同順序的判定
      gaps    —— gap_coverage_map 每個已覆蓋缺口的佐證案例判定（key 同 gap map）
      summary —— 各判定的數量
      requirements —— 補上 condition／logic_error 的需求（給畫面顯示）
    """
    from .suggest import list_free_vars
    params = function_params(source_code, func_name)
    free_vars = [v for v in list_free_vars(source_code, func_name) if v not in params]
    if not params and not free_vars:
        return None
    param_set = set(params) | set(free_vars)
    prepared = prepare_requirements(requirements or [], param_set)
    behavior = [r for r in prepared if r.get("category") == "behavior"]
    if not any(r.get("expected") is not None and (r.get("condition") or r.get("is_otherwise")) for r in behavior):
        return None

    def args_of(case: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(case, dict) or not all(p in case for p in params):
            return None
        # 參數＋條件式用到的非參數名稱（執行時後者會被設成全域變數）
        return {p: case[p] for p in params + [v for v in free_vars if v in case]}

    # 測試案例＋各缺口的佐證案例，去重後只執行一次
    suite = raw.get("test_suite") or []
    gap_map = raw.get("gap_coverage_map") or {}
    unique: dict[str, dict[str, Any]] = {}

    def key_of(args: dict[str, Any]) -> str:
        return json.dumps(args, sort_keys=True, default=repr)

    suite_keys = []
    for case in suite:
        args = args_of(case)
        k = key_of(args) if args is not None else None
        if args is not None:
            unique.setdefault(k, args)
        suite_keys.append(k)
    gap_keys = {}
    for gap_key, info in gap_map.items():
        if not isinstance(info, dict) or info.get("status") != "covered":
            continue
        args = args_of(info.get("test_case") or {})
        if args is None:
            continue
        k = key_of(args)
        unique.setdefault(k, args)
        gap_keys[gap_key] = k

    ordered = list(unique.items())
    runs = _run_cases(source_code, func_name, [args for _, args in ordered])
    judged = {k: _judge(args, run, behavior) for (k, args), run in zip(ordered, runs)}

    cases = [judged.get(k) if k else None for k in suite_keys]
    gaps = {gap_key: judged[k] for gap_key, k in gap_keys.items()}
    summary = {"pass": 0, "fail": 0, "conflict": 0, "unspecified": 0}
    for verdict in judged.values():
        summary[verdict["verdict"]] += 1
    summary["total"] = len(judged)
    return {"cases": cases, "gaps": gaps, "summary": summary, "requirements": prepared}
