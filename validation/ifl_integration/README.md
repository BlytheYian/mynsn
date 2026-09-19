# IFL 整合測試

本目錄直接呼叫現有 `IFLOrchestrator.run()` 和 Z3，將 IFL 實際執行過的候選交給獨立 pair 驗證，再凍結 V0、補強、凍結最終套件及評估 held-out。

原始系統程式沒有修改。`adapter.py` 只在實驗程序中替換已知不可靠的 probe 執行與 pair 判定；IFL 調度、SMT、prompt、sampler 與 acceptance gate 仍使用 repository 程式。

## 執行

```powershell
validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_integration/test_adapter.py
validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_integration/integrate.py
```

本地 `.venv` 只安裝 IFL 執行所需的 `z3-solver`、`pydantic-settings` 與其相依套件，已被 repository 的 `.gitignore` 排除。

## 本輪範圍

- 真正執行 IFLOrchestrator、Z3、PromptConstructor、LLMSampler、AcceptanceGate。
- 模型後端使用現有 `MockLLMBackend`，候選從輸入域依固定 seed 排列；沒有呼叫線上 API，也沒有測量真實 LLM 能力。
- V0 只能使用 IFL 實際執行的候選；有限域不協助形成 baseline。
- 補強方法只取得 guidance mutants；所有 suite 凍結後才執行 held-out。
- 新增 `six_way_gate`、`shipping_rule` 作首次使用的合成案例。它們仍不代表真實專案。
- 字串、浮點及 list 在執行前標為不支援；除法轉換失敗保留為 IFL 錯誤。

主要結果在 [artifacts/report.md](artifacts/report.md)，完整逐次資料在 `artifacts/report.json`、`ifl_statuses.json`、`baselines.json` 與 `frozen_suites.json`。

## 真實 LLM 小規模測試

若環境已設定 `OPENAI_API_KEY`，可執行：

```powershell
validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_integration/real_llm.py
```

此指令會產生 API 使用費。本輪使用 `gpt-4.1-mini`、temperature 0、單一 seed，以及三個案例；結果位於 [artifacts/real_llm/report.md](artifacts/real_llm/report.md)。金鑰只從環境讀取，不寫入產物。

## BugsInPy 真實錯誤切片

```powershell
validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_integration/evaluate_real_bugs.py
```

此程序核對 BugsInPy metadata 與 patch，先生成並凍結測試套件，再揭露 7 個修補前控制邏輯切片。它是 int／bool 邏輯層級的驗證，不是完整舊版專案環境重現。結果位於 [artifacts/real_bugs/report.md](artifacts/real_bugs/report.md)。

## 完整專案回歸重播

完整專案版本位於 `validation/external/full_runs/`，各目錄必須先固定到報告列出的 BugsInPy commit。PySnooper 需要額外 runtime dependencies：

```powershell
validation/ifl_integration/.venv/Scripts/python.exe -m pip install -r validation/ifl_integration/requirements-full-projects.txt
validation/ifl_integration/.venv/Scripts/python.exe -B validation/ifl_integration/full_project_replay.py
```

報告位於 [artifacts/full_projects/report.md](artifacts/full_projects/report.md)。此步驟驗證完整專案的 fixed／buggy 回歸行為；它也列出目前 IFL 尚不能直接生成測試的 API 能力缺口。
