# IFL-Test 2.1 獨立驗證

此目錄驗證新版工作規格的部分判定與流程，不修改原始系統。使用 Python 標準函式庫與 repository 的 ASTParser；無套件安裝、網路、LLM 或付費 API 呼叫。

從 repository 根目錄執行：

```powershell
python -B validation/ifl_v2/run.py
python -B validation/ifl_v2/artifacts/test_frozen_replay.py
```

第一個指令重新產生 `artifacts/` 中的結果；第二個只重播已凍結結果。`-B` 避免建立 Python bytecode cache。`test_frozen_replay.py` 也可交給 pytest，但這次環境沒有 pytest，實際執行的是同檔案的 Python 入口與 assertions。

## 範圍

- 12 類人工編寫的結構語料：門檻、遮蔽、巢狀 early return、AND/OR、局部運算、迴圈、短路除法、字串、有限浮點、list、helper、宣告例外。
- 輸入域是預先列出的有限集合，不代表所有整數、浮點或 Python 物件。
- 同一通用引擎處理全部語料。函式名稱只用於識別與報告，不用於生成、改 mutant 或指定成功輸入。
- 原始 ASTParser 實際被呼叫；結構 V0 使用有限域配對，並非生產 IFL／Z3／LLM 的結果。
- runtime trace 保持程式未插樁；在局部狀態快照上推導純條件真值，明確標記 derived。未知、副作用或同一行歧義不補值。
- subprocess replay 是可信本機測試的程序隔離，沒有 OS 級安全沙箱；只執行本目錄控制語料。

## 比較方法

執行前保存 manifest，依 AST 位置群組分割 guidance／held-out，同一位置的 mutants 不跨組。每個 seed 的結構 V0 先凍結，各方法從同一 V0 與 characterization oracle 開始。生成函式拒絕 held-out 輸入，所有方法凍結後才啟動 held-out 評估。

三種方法都是 mutation-feedback 接受規則，差別只有新候選排序：

| 方法 | 候選排序 |
| --- | --- |
| random | 固定 seed 的隨機順序 |
| boundary | 接近原程式 literals 的值優先 |
| targeted | 接近 surviving guidance mutant 子式中的 literals，優先相關輸入名稱；無法對應時保留隨機順序 |

每函式／每 seed 最多 8 個新候選、3 個新增測試。執行數與提早停止皆記錄，不宣稱時間／呼叫成本完全一致。Targeted 沒有反向解算局部變數，也未將 RIPR 當作搜尋策略；這是要驗證的差距，不藏入函式特例。

接受測試需在固定 Oracle 下揭露至少一個 guidance mutant。未接受候選保留 queries，不能混入套件；baseline 只由有效 pair 成員組成。每個接受理由在最終獨立重算的觀察表上重新核對。

## 產物

| 檔案 | 用途 |
| --- | --- |
| `artifacts/report.md` | 結果、基準比較、限制與原始系統缺陷 |
| `artifacts/report.json` | 所有函式／方法／seed／mutant 的結果 |
| `artifacts/manifest.json` | 語料、operators、分割、預算、環境與版本 hash |
| `artifacts/baselines.json` | 第一次凍結的 V0、pair 與未覆蓋清單 |
| `artifacts/frozen_suites.json` | 第二次凍結的各方法套件、候選、接受與停止原因 |
| `artifacts/trace_evidence.json` | 原始程式輸入、事件、邏輯推導與輸出 |
| `artifacts/finite_domain_audit.json` | 凍結後窮舉的 mutant 區分輸入、錯誤與域內分類 |
| `artifacts/replay_request.json` | 未插樁來源與凍結預期結果，可獨立程序重播 |
| `artifacts/protected_sources.json` | 既有 tracked 檔案前後 SHA-256 |
| `artifacts/contracts.txt` | 已知答案與負向契約測試結果 |

## 結果的解讀

控制測試通過只支持已涵蓋的契約；原始系統回歸中的 FAIL 是未修改的真實缺陷。自動流程成功不等於原始產品完成，也不等於對未見錯誤有效。所有 held-out 結果，包括零新增揭露，均保留。

這份語料已用於開發與檢查驗證器，不是未接觸的外部 benchmark。若依本輪結果改進策略，應使用新版本與另行封存的驗證資料，不能繼續把此 held-out 宣稱為未見資料。

下一階段優先處理原始 probe 與覆蓋判定，再接入真正 IFL。增加策略時分別驗證局部變數依賴、跨路徑補強與 Oracle 來源；最後再以封存專案／真實 bug-fix pairs 評估外部效度。
