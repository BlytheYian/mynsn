# BugsInPy 真實錯誤切片驗證

本評估先由實際 IFL 流程產生並凍結測試套件，再揭露 BugsInPy 修補前版本。
每個案例擷取補丁中的整數／布林控制邏輯；切片由研究者閱讀補丁後設計，屬回溯性測試。

- 7 個錯誤切片 × 3 seeds，共 21 次 IFL baseline。
- Baseline 使用既有 MockLLMBackend；IFL 共呼叫 SMT 23 次、Mock 17 次。
- 固定版與錯誤版獨立重播 82 個案例，失敗 0 個。
- 57 個受保護的原始程式檔案維持不變。

## IFL baseline

| Pair | Seed | 狀態 | Pair／條件 | V0 大小 | 未覆蓋 |
| --- | --- | --- | --- | --- | --- |
| ansible-2 | 7 | completed | 1/1 | 2 |  |
| ansible-2 | 19 | completed | 1/1 | 2 |  |
| ansible-2 | 43 | completed | 1/1 | 2 |  |
| ansible-15 | 7 | completed | 1/1 | 2 |  |
| ansible-15 | 19 | completed | 1/1 | 2 |  |
| ansible-15 | 43 | completed | 1/1 | 2 |  |
| luigi-18 | 7 | completed | 2/2 | 3 |  |
| luigi-18 | 19 | completed | 2/2 | 3 |  |
| luigi-18 | 43 | completed | 2/2 | 3 |  |
| luigi-19 | 7 | completed | 3/3 | 4 |  |
| luigi-19 | 19 | completed | 3/3 | 4 |  |
| luigi-19 | 43 | completed | 3/3 | 4 |  |
| tornado-14 | 7 | completed | 1/1 | 2 |  |
| tornado-14 | 19 | completed | 1/1 | 2 |  |
| tornado-14 | 43 | completed | 1/1 | 2 |  |
| youtube-dl-1 | 7 | completed | 2/3 | 3 | D3.c1 |
| youtube-dl-1 | 19 | completed | 3/3 | 4 |  |
| youtube-dl-1 | 43 | completed | 2/3 | 3 | D3.c1 |
| keras-28 | 7 | completed | 2/2 | 3 |  |
| keras-28 | 19 | completed | 2/2 | 3 |  |
| keras-28 | 43 | completed | 2/2 | 3 |  |

## 真實錯誤揭露結果

表格以 7 個錯誤 × 3 seeds 的 21 次執行為分母；三個 seeds 不是 21 個獨立錯誤。補強只用 guidance mutants，套件凍結後才執行錯誤版本。

| 方法 | V0／補強後（21 次） | V0／補強後（7 個錯誤） | 候選查詢 | 新增測試 | mutant 執行 |
| --- | --- | --- | --- | --- | --- |
| random | 11 → 16 | 5 → 6 | 26 | 7 | 87 |
| boundary | 11 → 15 | 5 → 6 | 31 | 6 | 96 |
| targeted | 11 → 16 | 5 → 6 | 26 | 7 | 87 |

`random` 是隨機排列候選，仍須通過 mutant kill 才接受；`targeted` 是變異位置附近的候選排序，尚非完整 RIPR 或 LLM 引導。所有方法共享 V0、候選上限與接受規則。

排除 youtube-dl-1 與 keras-28 兩個較易簡化失真的切片後，5 個錯誤 × 3 seeds：random／targeted 為 9/15 → 12/15，boundary 為 9/15 → 11/15。
按兩項基本輸入一致性檢查，揭露 witness 中違規者為 0；這不是完整的原專案輸入驗證。

各 pair／seed 的 witness input 索引保存在 `report.json`，可直接追溯。

## 限制

這是讀過補丁後製作的 BugsInPy 可執行控制邏輯切片。生成器未取得錯誤版本，但研究者設計切片時已知補丁；不具前瞻性封存盲測的證據強度。
同一錯誤的三個 seeds 彼此相關，未做統計顯著性檢定；random 與 targeted 此輪揭露相同，不能宣稱引導策略優於隨機排序。
完整專案驗證仍需處理舊版 Python、依賴與物件狀態，並擴充 IFL 目前的輸入型別範圍。
