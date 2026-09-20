"""
批次品質判定（兩個決策節點，多重短路保護除法）

Decision D1（主判定，k=4）：
  c1: is_certified
  c2: sample_size != 0
  c3: (passed * 10) // sample_size >= 8   -- 被 c2 保護，避免除以零（整數化的 ≥80% 判定）
  c4: retries <= max_retries

Decision D2（巢狀在 D1 的 else 分支裡，k=3，比較歷史基準）：
  c5: baseline_total != 0
  c6: (baseline_passed * 10) // baseline_total >= 5   -- 被 c5 保護（整數化的 ≥50% 判定）
  c7: retries < max_retries

註：比率判定原本用 `/`（ast.Div）寫 `passed / sample_size >= 0.8`，但
ifl_mcdc/layer2/smt_synthesizer.py 的 BinOp 白名單只支援
Add/Sub/Mult/FloorDiv/Mod，沒有 Div，會直接丟
`NotImplementedError: Unsupported binary operator: Div`。改用 `//`
（FloorDiv，合成器有支援）保留「除以零」的短路保護展示目的，並把門檻
乘 10 轉成整數比較，避免精度問題。

特性：
  - 兩個決策節點，D2 巢狀在 D1 的 else 裡（仿 tcas.py 的攤平巢狀風格），
    可驗證探針注入對巢狀 if 的完整覆蓋（TC-U-13）。
  - 兩個獨立的「除以零」短路保護點（c2→c3、c5→c6）：在真實 Python
    短路語意下，sample_size=0 時 c3 永遠不會被求值，baseline_total=0
    時 c6 永遠不會被求值。若探針注入在組合前就強制對每個原子條件各自
    求值（繞過短路），這兩種輸入會分別在 D1、D2 觸發 ZeroDivisionError。
  - retries/max_retries、retries/max_retries 這類純 int 比較條件穿插在
    除法保護旁邊，用來確認強制求值造成的假 False 值，會不會被
    coverage_engine 的 `_others_ok` 誤判成「非目標條件維持不變」，進而
    產生看似有效、實際建立在假象上的 Independence Pair。

用途：不是拿來測 IFL 正常生成流程，而是拿來驗證 probe_injector 對
短路求值＋巢狀決策的處理是否正確，刻意脫離現有 fixtures，避免跟既有
覆蓋率基準測試混在一起。
"""


def evaluate_batch_quality(
    is_certified: bool,
    sample_size: int,
    passed: int,
    retries: int,
    max_retries: int,
    baseline_total: int,
    baseline_passed: int,
) -> int:
    """批次品質判定（兩個決策節點，多重短路保護除法）"""
    if (
        is_certified
        and sample_size != 0
        and (passed * 10) // sample_size >= 8
        and retries <= max_retries
    ):
        return 1
    else:
        if (
            baseline_total != 0
            and (baseline_passed * 10) // baseline_total >= 5
            and retries < max_retries
        ):
            return 2
        return 0
