# IFL-Test v3 最終 Mutation Tables

## Table V-compatible Mutation Score

下表以每個 fixture、每個 seed 的完整 frozen mutant pool 為分母：

```text
paper_compatible_ms = killed_mutants / all_generated_mutants
```

每個 fixture 先計算 seeds `7、19、43` 的平均值；`Arithmetic mean` 再對六個 fixture 做不加權算術平均。所有方法使用同一份 Mutant Manifest：`585aea383c77f3bc254dad8da4b172e25d74c028f66d2047baca778c15b56e9e`。

| Method | vaccine_eligibility | loan_approval | surgery_risk | icu_admission | gpca_alarm | tcas_sir | Arithmetic mean |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Loop A Baseline | 11.11% | 0.00% | 0.00% | 0.00% | 55.56% | 22.22% | 14.81% |
| Random | 11.11% | 0.00% | 33.33% | 0.00% | 55.56% | 22.22% | 20.37% |
| Boundary | 22.22% | 11.11% | 33.33% | 100.00% | 66.67% | 22.22% | 42.59% |
| LLM one-shot | 66.67% | 55.56% | 100.00% | 100.00% | 77.78% | 22.22% | 70.37% |
| Mutation Feedback-only | 66.67% | 55.56% | 100.00% | 100.00% | 100.00% | 22.22% | **74.07%** |
| Feedback + Execution Evidence | 66.67% | 44.44% | 100.00% | 100.00% | 100.00% | 22.22% | 72.22% |

完整機器可讀資料位於 `paper_table_analysis/paper_style_mutation_table.csv`；該 CSV 使用 `[0, 1]` 比率，表格則顯示百分比。

## Targeted Guidance Repair

這張表只計算 Loop A Baseline 原先未殺死的 36 個 Guidance mutant-seed targets，不是完整 Mutation Score。

| Method | Guidance kills | Guidance repair rate | Held-out kills | Held-out kill rate |
| --- | ---: | ---: | ---: | ---: |
| Loop A Baseline | 0/36 | 0.00% | 9/21 | 42.86% |
| Random | 1/36 | 2.78% | 9/21 | 42.86% |
| Boundary | 7/36 | 19.44% | 9/21 | 42.86% |
| LLM one-shot | 17/36 | 47.22% | 10/21 | 47.62% |
| Mutation Feedback-only | **19/36** | **52.78%** | 10/21 | 47.62% |
| Feedback + Execution Evidence | 18/36 | 50.00% | 10/21 | 47.62% |

`19/36` 與 `74.07%` 分屬不同分母並獨立保存：前者是 targeted Guidance repair rate；後者是六個 fixture 的 Table V-compatible Mutation Score 算術平均。兩者不得互換。

## Valid-only Mutation Score

Frozen manifest 沒有逐 mutant 的 equivalent/non-equivalent 分類，因此：

```text
valid_only_ms = NOT_COMPUTABLE
reason = EQUIVALENT_STATUS_NOT_RECORDED
```

Registry 未產生不支援的 mutant，仍不能把未知的 equivalent count 自行當成零。完整 `NOT_COMPUTABLE` 表位於 `paper_table_analysis/valid_only_mutation_table.csv`。
