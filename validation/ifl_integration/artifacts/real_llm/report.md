# 真實 LLM IFL 小規模測試

Provider：OpenAI；模型：`gpt-4.1-mini`；temperature：0；seed：7。
API key 僅從環境讀取，沒有寫入請求、結果或報告。

總 API 呼叫 8 次；prompt tokens 6133；completion tokens 156。
凍結原始程式觀察重播 15 次，失敗 0 次。
57 個原始 tracked 檔案雜湊一致。

| 函式 | 狀態 | IFL 迭代 | SMT／API 呼叫 | IFL 宣稱 coverage | 驗證 pair／條件 | V0 大小 | Guidance kill | Held-out kill |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| masked_value | completed | 1 | 1／1 | 1.0 | 2/2 | 3 | 1/2 | 1/1 |
| six_way_gate | completed | 5 | 5／5 | 1.0 | 6/6 | 7 | 4/4 | 3/3 |
| shipping_rule | completed | 1 | 2／2 | 1.0 | 3/3 | 5 | 2/3 | 3/3 |

## 與 Mock 的同 seed 診斷比較

兩者使用相同 IFL、Z3、域與 pair 驗證；只比較 seed=7 的 V0。樣本量不足以推論模型優劣。

| 函式 | Mock／真實 V0 大小 | Guidance kill（Mock／真實） | Held-out kill（Mock／真實） |
| --- | --- | --- | --- |
| masked_value | 2／3 | 1/2／1/2 | 1/1／1/1 |
| six_way_gate | 7／7 | 4/4／4/4 | 3/3／3/3 |
| shipping_rule | 4／5 | 2/3／2/3 | 3/3／3/3 |

這次只評估真實模型是否能走通 IFL 生成與形成可重播 V0。Mutant 分數在 V0 凍結後計算，沒有回饋模型。
三個案例的 mutation 揭露數與 Mock 相同；真實模型在兩個案例多使用 1 個 V0 測試。沒有測試補強後的外部泛化。

重跑會再次產生 API 費用：`validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_integration/real_llm.py`。
