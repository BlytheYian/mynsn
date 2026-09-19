# Fixed-first 完整專案候選比較

兩個 pair 均先以 fixed commit 生成並凍結套件，再首次執行 buggy commit。

| Method | Detected runs | Total runs |
| --- | --- | --- |
| ifl | 6 | 6 |
| random | 6 | 6 |
| boundary | 6 | 6 |

All methods detected both simple held-out pairs in every seed. This supports runtime replay, but shows no IFL advantage over random or boundary selection.

## Scope limit

Production IFL currently has no mutation registry, guidance-mutant loop, RIPR diagnosis, or enhancement acceptance gate. These are candidate-generation comparisons, not evidence for mutation-guided IFL compensation.
