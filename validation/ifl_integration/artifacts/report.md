# IFL 整合測試報告

本次直接呼叫 repository 的 IFLOrchestrator.run，使用真正 Z3；模型介面使用既有 MockLLMBackend。
實驗 adapter 取代探針執行與事件配對，保留原始調度、SMT、prompt、sampler、gate 程式。尚未驗證真實 LLM 或線上 API。

- IFL 正常完成 33 次；錯誤／逾時 0 次；輸入型別不支援 3 類。
- 實際 SMT synthesize 呼叫 369 次；Mock 模型呼叫 183 次。
- Adapter 正確性檢查 10 項通過；凍結觀察重播 457 次，失敗 0 次。
- 57 個原始 tracked 檔案 SHA-256 一致。

## IFL 執行與重新驗證

V0 僅從 IFL 實際執行過的候選配對，沒有用有限域窮舉補足。
原始 test_suite 可能沒有保存 pair 兩端，因此以完整 IFL 候選池重新驗證、一次納入 pair 兩端。
原始 final_coverage 只列為診斷；adapter 的 event coverage 與輸出 V0 都必須有完整且可重播的 pair。
不對局部狀態做整個程式的精確符號模型，因此停用預先不可行排除；SMT 在實際 IFL 迴圈中仍照常生成。

| 函式 | Seed | IFL 狀態 | 迭代 | SMT / Mock 呼叫 | 驗證 pair／條件 | V0 大小 | 原因 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| threshold | 7 | completed | 0 | 0 / 0 | 1/1 | 2 |  |
| threshold | 19 | completed | 0 | 0 / 0 | 1/1 | 2 |  |
| threshold | 43 | completed | 0 | 0 / 0 | 1/1 | 2 |  |
| masked_value | 7 | completed | 1 | 1 / 1 | 2/2 | 2 |  |
| masked_value | 19 | completed | 1 | 1 / 1 | 2/2 | 3 |  |
| masked_value | 43 | completed | 0 | 0 / 0 | 2/2 | 3 |  |
| nested_return | 7 | completed | 0 | 0 / 0 | 3/3 | 4 |  |
| nested_return | 19 | completed | 12 | 11 / 7 | 3/3 | 4 |  |
| nested_return | 43 | completed | 0 | 0 / 0 | 3/3 | 4 |  |
| and_or | 7 | completed | 3 | 3 / 3 | 3/3 | 4 |  |
| and_or | 19 | completed | 1 | 2 / 3 | 3/3 | 5 |  |
| and_or | 43 | completed | 5 | 5 / 4 | 3/3 | 4 |  |
| local_arithmetic | 7 | completed | 12 | 11 / 11 | 0/2 | 0 |  |
| local_arithmetic | 19 | completed | 12 | 11 / 11 | 0/2 | 0 |  |
| local_arithmetic | 43 | completed | 12 | 11 / 11 | 0/2 | 0 |  |
| bounded_loop | 7 | completed | 12 | 73 / 20 | 0/2 | 0 |  |
| bounded_loop | 19 | completed | 12 | 73 / 20 | 0/2 | 0 |  |
| bounded_loop | 43 | completed | 12 | 73 / 20 | 0/2 | 0 |  |
| guarded_division | 7 | completed | 12 | 12 / 0 | 1/2 | 2 |  |
| guarded_division | 19 | completed | 12 | 12 / 0 | 1/2 | 2 |  |
| guarded_division | 43 | completed | 12 | 12 / 0 | 1/2 | 2 |  |
| string_rules | — | unsupported | — | 0 / 0 | —/— | — | unsupported-input-types:text |
| finite_float | — | unsupported | — | 0 / 0 | —/— | — | unsupported-input-types:x |
| list_rules | — | unsupported | — | 0 / 0 | —/— | — | unsupported-input-types:items |
| helper_call | 7 | completed | 1 | 1 / 1 | 2/2 | 2 |  |
| helper_call | 19 | completed | 1 | 1 / 1 | 2/2 | 3 |  |
| helper_call | 43 | completed | 0 | 0 / 0 | 2/2 | 3 |  |
| declared_exception | 7 | completed | 12 | 9 / 0 | 1/2 | 2 |  |
| declared_exception | 19 | completed | 0 | 0 / 0 | 2/2 | 3 |  |
| declared_exception | 43 | completed | 0 | 0 / 0 | 2/2 | 3 |  |
| six_way_gate | 7 | completed | 5 | 19 / 31 | 6/6 | 7 |  |
| six_way_gate | 19 | completed | 5 | 14 / 19 | 6/6 | 7 |  |
| six_way_gate | 43 | completed | 3 | 11 / 16 | 6/6 | 7 |  |
| shipping_rule | 7 | completed | 1 | 1 / 1 | 3/3 | 4 |  |
| shipping_rule | 19 | completed | 0 | 0 / 0 | 3/3 | 4 |  |
| shipping_rule | 43 | completed | 1 | 2 / 2 | 3/3 | 3 |  |

## 固定 V0 後的補強

三方法均使用同一 V0、固定 Oracle、8 個候選／3 個新增測試上限；guidance 只挑戰已有 pair 的決策。
所有方法凍結後才執行 held-out。下表分母含全部生成 mutants，survivors 不排除或當作等價；這次沒有做全域等價判定。
舊語料已在上一輪觀察過 mutants，只能作開發回歸。新增語料 six_way_gate／shipping_rule 的 split 在執行前保存；仍屬合成資料。
IFL 發生錯誤的 run 只保留部分候選作診斷，不納入下列成功整合成效表。

| 語料 | 方法 | Guidance 基線 → 補強（跨 seeds 加總） | Held-out 基線 → 補強（跨 seeds 加總） |
| --- | --- | --- | --- |
| 舊語料回歸 | random | 37 → 49 / 66 | 24 → 24 / 39 |
| 舊語料回歸 | boundary | 37 → 53 / 66 | 24 → 24 / 39 |
| 舊語料回歸 | targeted | 37 → 54 / 66 | 24 → 24 / 39 |
| 新增語料 | random | 19 → 19 / 21 | 17 → 17 / 18 |
| 新增語料 | boundary | 19 → 19 / 21 | 17 → 17 / 18 |
| 新增語料 | targeted | 19 → 21 / 21 | 17 → 17 / 18 |

## 結論與限制

此結果用來判斷 IFL→候選驗證→V0→挑戰補強→凍結→獨立重播的接口是否接通，不是線上 LLM 能力評估。
純條件邏輯值來自未插樁執行的局部狀態推導，並非認證 MC/DC。程序有逾時與 Python 步數限制，僅供可信 fixture。
未支援型別、IFL 錯誤、未覆蓋與 survivor 均保留。原始系統的已知缺陷尚未修入生產程式。
原始 IFL 的較大領域／helper／局部變數建模，以及真正 LLM 的策略效果，仍需後續驗證。

重跑：`validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_integration/integrate.py`。
重播：`validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_v2/replay.py validation/ifl_integration/artifacts/replay_request.json`。
