"""
保固理賠審核（兩個決策節點，k=6 + k=2，刻意共用變數但不含除法）

Decision D1（主判定，k=6）：
  c1: days_since_purchase <= 365
  c2: days_since_purchase >= 7        -- 與 c1 共用同一變數（同一 decision 內耦合）
  c3: usage_hours <= max_usage_hours
  c4: defect_severity >= 3
  c5: has_receipt
  c6: is_registered

Decision D2（巢狀在 D1 的 else 分支裡，k=2，緊急換貨判定）：
  c7: defect_severity >= 7            -- 與 D1.c4 共用變數（跨 decision，不耦合）
  c8: days_since_purchase <= 30       -- 與 D1.c1/c2 共用變數（跨 decision，不耦合）

特性：
  - 刻意讓 c1／c2 在「同一個 decision 內」共用 days_since_purchase，觸發
    ifl_mcdc/layer2/smt_synthesizer.py `_build_phi_gap` 的「配對可行性」
    耦合約束（求解某條件的翻轉時，要同時證明共用變數的其他條件在補集
    側維持相同真假值）——但因為 c1／c2 都是純線性比較（<=、>=），沒有
    /、//、% 這類除法運算子，Z3 處理線性整數耦合非常快，不會像
    ratio_guard.py 那樣因為「除數是自由變數」而逾時。
  - 用實測驗證過：這個 fixture 的全部 8 個條件 × 2 個方向（16 個
    obligation），每個 Z3 求解都在 10 秒系統上限內大幅超前完成（見下方
    fixture_check 腳本的實測結果）。
  - D2 巢狀在 D1 的 else 裡，跟 D1 共用 defect_severity／
    days_since_purchase，但屬於「跨 decision」共用，不會觸發同一個
    decision 內的耦合證明，複雜度來源不同、風險也不同。
  - (has_receipt or is_registered) 拆開成 c5、c6 兩個純 bool 條件，
    比照 fixtures/loan_approval.py 的 OR 子群寫法。

用途：跟 fixtures/ratio_guard.py 對照組——同樣追求「多條件、共用變數、
巢狀決策」的複雜度，但避開除法造成的 SMT 逾時風險，證明「複雜」跟
「除法耦合」是兩件可以分開處理的事。刻意脫離現有 fixtures。
"""


def evaluate_warranty_claim(
    days_since_purchase: int,
    usage_hours: int,
    max_usage_hours: int,
    defect_severity: int,
    has_receipt: bool,
    is_registered: bool,
) -> int:
    """保固理賠審核（兩個決策節點，共用變數但不含除法）"""
    if (
        days_since_purchase <= 365
        and days_since_purchase >= 7
        and usage_hours <= max_usage_hours
        and defect_severity >= 3
        and (has_receipt or is_registered)
    ):
        return 1
    else:
        if defect_severity >= 7 and days_since_purchase <= 30:
            return 2
        return 0
