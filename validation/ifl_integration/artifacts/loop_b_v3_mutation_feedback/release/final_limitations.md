# IFL-Test v3 最終限制

1. **Development/retrospective evidence。** 六個 fixtures 已參與方法開發，不能當作全新外部驗證。
2. **重複 seed 並非獨立 bugs。** 三個 seeds 是相同 benchmark/mutant 的重複生成；36 個 Guidance targets 與 21 個 Held-out observations 都是 mutant-seed 單位。
3. **Equivalent mutant 未分類。** Frozen manifest 保存所有 generated mutants、operator、位置及 split，但沒有逐一確認 equivalence；因此 valid-only score 為 `NOT_COMPUTABLE`。
4. **Held-out transfer 很弱。** 最佳方法只從 `9/21` 增加到 `10/21`，不足以主張普遍泛化。
5. **Real-bug transfer 未測。** v3 沒有建立或執行新的 Historical Bug Pilot；不得把 Guidance 或 Held-out kills 改稱真實錯誤揭露。
6. **支援範圍受限。** 目前證據來自確定性 Python decision fixtures 與凍結的 predicate/mutation support；不代表通用測試平台。
7. **Oracle 性質。** 接受的測試主要使用 Original output snapshot 形成 regression oracle；它能保證行為差異可重播，不能獨立證明業務規格正確。
8. **LLM 樣本有限。** 模型固定為 `gpt-4.1-mini`、temperature `0.0`、seeds `7/19/43`；尚未評估其他模型或設定。
9. **統計能力有限。** one-shot 相對 Boundary 有 paired 支持，但 feedback-only 相對 one-shot 沒有顯著差異；cluster bootstrap 只作描述性解讀。
10. **成本結論有條件。** Feedback-only 的 per-kill 成本比 one-shot 略佳，但總 LLM calls/tokens 較高，不能宣稱全面成本優勢。
