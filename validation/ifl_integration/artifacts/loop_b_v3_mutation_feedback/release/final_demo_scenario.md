# IFL-Test v3 最終 Demo Scenario

## 目的

展示 Loop B v3 如何從一個 Loop A 未殺死的 Guidance Mutant，經過 mutation feedback 產生新的 Test + Oracle。這是 development demo，不是 Historical Bug Pilot。

## 固定輸入

- 使用 synthetic `classify(x)` fixture。
- Original predicate：`x < 10`。
- Mutated predicate：`x <= 10`。
- Loop A baseline：`x = 9` 與 `x = 11`；mutant 在 baseline 下存活。
- Input Contract：整數輸入。
- Held-out data 與 historical Buggy output 不進入 Prompt。

## Demo 流程

1. Mutant Registry 保存 operator、AST span、decision/condition mapping 與 source diff。
2. Baseline Challenge 確認 mutant 存活，建立 Surviving Mutant Queue。
3. 第一輪 LLM 取得 Original/Mutant source、diff、contract、baseline tests 與固定 JSON schema。
4. 若第一輪候選沒有殺死 mutant，Gap Analyzer 將證據分類後加入第二輪 Prompt。
5. 第二輪產生邊界輸入 `x = 10`。
6. Original 回傳 `"high"`，mutant 回傳不同結果。
7. 系統合成並重播：

```python
assert classify(10) == "high"
```

8. Evidence Gate 只在 Original PASS、Mutant FAIL、assertion 可重播且 test-oracle 非重複時接受 `REGRESSION_ORACLE_KILLED`。
9. Enhanced Suite Hash 與 Baseline Suite Hash 不同。

## 已保存證據

`synthetic/synthetic_end_to_end.json` 保存兩個 fixtures：第一輪直接 kill，以及第二輪 feedback kill。第二個 fixture 記錄 `llm_adapter_calls = 2`、`attempts = 2`、`accepted_tests = 1`、`suite_changed = true` 與 `second_round_feedback_present = true`。

## Demo 邊界

Demo 只證明 mutation-feedback 控制流程、Assertion synthesis、replay 與 Suite augmentation 能端到端運作。它不證明對未知 mutants、真實 bugs 或其他專案的泛化。
