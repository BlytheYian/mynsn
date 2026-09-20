# Held-out mutant kill overlap與測試多樣性分析

本分析只讀既有`loop_b_v2_retrospective_rebuild`結果；沒有修改Loop B、增加operator或重跑實驗。Guidance kills未納入kill matrix。

## Kill overlap

以`benchmark_id × mutant_id × seed`為單位共有21個held-out observations。LLM-only殺死12個，Loop A、Boundary與Loop B v2各殺死6、6、6個。

Loop A的6/21 **不是** LLM-only 12/21的子集合。Loop A有3個LLM-only未殺死的observations；LLM-only則有9個Loop A未殺死的observations。

| Pair | Intersection | Union | Jaccard | Right rescued | Right regressed |
|---|---:|---:|---:|---:|---:|
| llm_only vs loop_a | 3 | 15 | 0.200 | 3 | 9 |
| llm_only vs loop_a_boundary | 3 | 15 | 0.200 | 3 | 9 |
| llm_only vs loop_a_loop_b_v2 | 3 | 15 | 0.200 | 3 | 9 |
| loop_a vs loop_a_boundary | 6 | 6 | 1.000 | 0 | 0 |
| loop_a vs loop_a_loop_b_v2 | 6 | 6 | 1.000 | 0 | 0 |
| loop_a_boundary vs loop_a_loop_b_v2 | 6 | 6 | 1.000 | 0 | 0 |

## LLM-only unique kills

LLM-only相對Loop A多出9個held-out observations。Operator、AST位置與decision/condition可由mutant manifest確認；但正式結果沒有保存LLM-only suite inputs、逐測試trace或Original/Mutant outputs，因此不能判定是哪一個輸入與路徑造成kill。

## Suite與預算

| Method | Mean suite size | Candidate executions | Unique suite hashes | Mean MC/DC |
|---|---:|---:|---:|---:|
| llm_only | 15.50 | 426 | 18 | 32.4% |
| loop_a | 11.56 | 363 | 18 | 86.7% |
| loop_a_boundary | 14.39 | 88 | 18 | 86.7% |
| loop_a_loop_b_v2 | 12.39 | 101 | 18 | 86.7% |

實際輸入多樣性、boundary distance、完整path diversity與output diversity無法由suite hash和aggregate coverage還原。此外，LLM-only使用原benchmark iteration counts，而Boundary與Loop B只共享追加預算，因此suite size與總生成預算並不公平。

## Loop A discard問題

現有輸出沒有保存Loop A被拒絕的candidate inputs與rejection reasons，也沒有保存LLM-only的suite inputs，因此無法確認Loop A是否曾生成同一批有效測試、又因沒有增加MC/DC obligation而捨棄。

## 最終判定

**D. 現有證據不足以判定**

目前同時存在兩種合理解釋：LLM-only suite較大且總候選預算較高，或其輸入／行為較多樣；但缺少suite內容、boundary distance、trace與outputs，無法在A與B之間作出證據充分的選擇。所有held-out mutants又都屬同一`numeric_boundary_witness` operator，亦不足以支持C。
