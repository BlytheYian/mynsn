# IFL-Test v3 最終 Claims

## SUPPORTED

- Loop B v3 能將部分 Baseline-surviving Guidance Mutants 轉成可重播的 regression-oracle tests。Mutation Feedback-only 在本次 retrospective development evaluation 中殺死 `19/36` 個 targets。
- Mutation Feedback-only 的觀察值高於 Random `1/36`、Boundary `7/36` 與 LLM one-shot `17/36`。
- 至少一個 fixture 在第二輪 feedback 才形成 `Original PASS / Mutant FAIL`，證明迭代回饋路徑實際運作，不是 Boundary fallback。
- 83 份 frozen prompts 均未包含 Held-out mutant 或 historical Buggy feedback。
- Table V-compatible 分母確實為每個 fixture/seed 的 `all_generated_mutants`；所有方法共用相同 frozen mutant manifest。

## LIMITED

- Mutation Feedback-only 相對 one-shot 的 `19/36` 對 `17/36` 是描述性改善；paired exact McNemar `p = 0.625`，尚無穩定統計支持。
- Held-out 從 Baseline `9/21` 到 LLM methods `10/21` 只增加一個 mutant-seed observation，屬弱轉移證據。
- Feedback + Execution Evidence 為 `18/36`，沒有優於較精簡的 Feedback-only `19/36`。
- Table V-compatible `74.07%` 是六個 retrospective fixture means 的不加權平均；它不代表跨專案母體效果。

## NOT ESTABLISHED

- 未證明對未知 Mutants 的普遍泛化。
- 未證明 Historical Real Bugs 的揭露提升；v3 未執行新的 Historical Bug Pilot。
- 未證明跨專案、跨語言或一般 Python API/狀態程式的泛化。
- Guidance repair rate 不是 real-bug detection rate。
- 因 equivalent status 未分類，valid-only Mutation Score 尚未建立。
