# IFL-Test 2.1 獨立原型驗證報告

日期：2026-09-19。所有數值由 run.py 產生。

本輪驗證通用有限域原型與規格判定，未接入生產 IFL 雙迴圈、SMT、LLM、API 或 UI。
原型使用既有 ASTParser；候選排序、執行觀察、pair 驗證及 mutant 評估為獨立驗證程式。

- 固定語料：12 類合成函式、293 個完整列舉輸入。
- 控制檢查：17 項通過；pair 新執行重驗 75 組。
- 凍結套件原／变異程式的獨立程序重播：510 次，失敗 0 次。
- Mutants：46 個；域內等價 0、未決 0。
- 57 個既有 tracked 檔案 SHA-256 前後一致：True。

## 實驗邊界與公平性

先依 AST 位置分割 guidance／held-out，再凍結各 seed 的 V0；各方法只取得 guidance，全部套件凍結後才執行 held-out。
Random、Boundary、Targeted 共用 mutation kill 接受規則，只比較候選排序；Random 不是無回饋純隨機套件基準。
每函式／每 seed 上限 8 個新候選、3 個接受測試；方法可提早停止。另列實際 mutant 執行數，不主張等時間或速度優勢。
V0 以原程式全域列舉結果配對，並非既有 IFL 生成器。有限域答案只在最終評估生成，不供候選策略查詢。
Oracle 是固定 typed-output characterization；例外只有語料預先宣告類型可作觀察，其他執行錯誤／step-limit 不算 kill。
Trace 只記錄 decision 行的局部狀態，邏輯值另於純表達式快照推導；並非實際條件探針或認證 MC/DC。
相同函式的 held-out 不是跨專案資料；位置群組隔離也不保證巢狀 mutants 語意獨立。

## 方法比較

以下是每個 seed 在全部函式上的 kill 數平均；分母為域內有有效區分輸入的 mutants。

| 方法 | Guidance 基線 → 補強 | Held-out 基線 → 補強 | Held-out 新增範圍（3 seeds） | 平均新增測試 | 平均候選 |
| --- | --- | --- | --- | --- | --- |
| random | 19.00 → 25.00 / 28 | 14.67 → 14.67 / 18 | 0–0 | 6.00 | 50.33 |
| boundary | 19.00 → 28.00 / 28 | 14.67 → 14.67 / 18 | 0–0 | 9.00 | 34.33 |
| targeted | 19.00 → 27.33 / 28 | 14.67 → 14.67 / 18 | 0–0 | 8.33 | 23.67 |

逐 seed 數值及逐 mutant 證據保存在 report.json；未做顯著性檢定。

**本輪三種策略的 held-out 新增揭露均為 0。可以確認 guidance 補強與證據重播流程，不能據此宣稱對未見錯誤有新增揭露能力。**

## 逐函式結果

此表列 targeted，seed=7；完整 3 seeds × 3 方法全部保存，沒有排除失敗或無提升函式。

| 函式 | 輸入數 | 有效 pair／條件 | Guidance kill 前→後 | Held-out kill 前→後 | 停止原因 |
| --- | --- | --- | --- | --- | --- |
| threshold | 11 | 1/1 | 1→2 / 2 | 0→0 / 0 | guidance-complete |
| masked_value | 22 | 2/2 | 1→2 / 2 | 1→1 / 1 | guidance-complete |
| nested_return | 77 | 3/3 | 3→4 / 4 | 1→1 / 2 | guidance-complete |
| and_or | 44 | 3/3 | 3→3 / 3 | 2→2 / 3 | guidance-complete |
| local_arithmetic | 22 | 2/2 | 1→1 / 2 | 1→1 / 1 | candidate-budget-exhausted |
| bounded_loop | 35 | 2/2 | 2→2 / 2 | 1→1 / 2 | guidance-complete |
| guarded_division | 11 | 1/2 | 2→3 / 3 | 1→1 / 1 | guidance-complete |
| string_rules | 12 | 3/3 | 2→2 / 2 | 2→2 / 3 | guidance-complete |
| finite_float | 14 | 2/2 | 1→2 / 2 | 1→1 / 1 | guidance-complete |
| list_rules | 12 | 2/2 | 1→2 / 2 | 1→1 / 1 | guidance-complete |
| helper_call | 22 | 2/2 | 1→2 / 2 | 1→1 / 1 | guidance-complete |
| declared_exception | 11 | 2/2 | 1→2 / 2 | 2→2 / 2 | guidance-complete |

0 個 held-out 的函式不提供 held-out 成效證據。未完成 pair 保留 uncovered，不當成 infeasible。

## 原始系統的唯讀回歸結果

下列 FAIL 是原始實作的實測缺陷，不是已修復項目：

| 檢查 | 預期 | 實際 | 結果 |
| --- | --- | --- | --- |
| production_short_circuit | `{"status": "return", "type": "int", "value": 0}` | `{"status": "return", "type": "int", "value": 1}` | FAIL |
| production_while | `{"status": "return", "type": "int", "value": 2}` | `{"status": "step-limit"}` | FAIL |
| production_missing_condition | `0.0` | `0.5` | FAIL |
| production_event_overwrite | `[true, false]` | `[false, false]` | FAIL |

## 成本與重現

原始結構列舉 293 次；三方法／三 seeds guidance 搜尋 849 次 mutant 執行；最終有限域 mutant 審核另需 1312 次。pair 重驗、RIPR 診斷、控制案例與重播額外計算，以上分類不是總成本加總；不以快取或窮舉答案聲稱生成器效率。

執行：`python -B validation/ifl_v2/run.py`。重播：`python -B validation/ifl_v2/artifacts/test_frozen_replay.py`。
pytest-compatible 檔案已提供，使用 Python 直接執行相同 assertions；本環境未安裝 pytest，不宣稱跑過 pytest runner。

Manifest hash：`a57b9b1b940d0524562788cedd69133c02e651bfab124ebe3b00d1cbf088371f`。凍結套件 hash：`53bd167b39c1186e4689df9073a1a655c70a74d997baa3133e96ba2ed41e6374`。

## 主張與仍缺少的證據

| 主張 | 本輪證據 | 尚缺／判定 |
| --- | --- | --- |
| 判定規則與凍結套件可重播 | 控制案例、pair 重驗、獨立程序重播 | 本語料下成立；不代表全部 Python |
| 多函式可自動分析與補強 | 12 類、共用引擎、無依函式名的生成特例 | 本原型範圍成立，缺真實專案 |
| Targeted 優於 Random／Boundary | 同 V0／Oracle／候選上限比較 | 依上表判讀，不預設勝出，不宣稱顯著 |
| RIPR 引導、SMT、LLM 有額外價值 | 部分 RIPR 僅供診斷 | 未驗證，需接入及消融 |
| 原始平台可直接提供新版功能 | 原始系統回歸檢查 | 尚未成立；先處理探針與 pair 正確性 |
| 能偵測未見真實錯誤 | 沒有真實 bug-fix pairs | 未驗證，不能以 synthetic held-out 代替 |
