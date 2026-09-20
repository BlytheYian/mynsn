# IFL-Test 畢業專題工作規格（第二版）

> 更新日期：2026-09-19。版本：2.4（加入完整專案 scenario runtime 驗證）。狀態：系統架構基線、獨立原型驗證與 P0 執行期底座完成；完整專案情境可執行，跨專案策略成效仍待更大封存評估。
>
> 本版取代原定案版。正式檔名沿用 `IFL-Test-Graduation-Project-Work-Spec.md`。
>
> V 階段曾採唯讀驗證；P0 實作階段已獲授權修改 `ifl_mcdc/` 與 `ifl_api/`。`mynsn/` 仍未修改。

## 1. 專題定位

**IFL-Test：基於 MC/DC 與錯誤揭露證據的智慧測試生成與補強平台**

**IFL-Test: An Evidence-Guided Test Generation and Enhancement Platform for MC/DC Decision Logic**

本專題將 IFL 流程做成可操作、可重播、可追溯的測試系統。使用者提供 Python 程式、輸入規格與判定依據，系統分析決策結構、生成測試、挑戰既有測試的錯誤揭露能力，再依證據補強輸入或斷言，輸出測試套件與缺口報告。

主要成果是完整系統。實驗用來確認判定可信、流程可自動執行及適用範圍；不以在所有資料上勝過其他生成器作為系統成立的前提。「可靠」表示每項成功宣稱都有可重播證據，未完成工作則有明確原因；不能承諾任何 Python 程式皆可達成 100% MC/DC 或找出所有錯誤。

## 2. 修訂重點與理論基礎

1. 雙迴圈共用測試與證據池；已覆蓋的 obligation 可立即接受挑戰，不必等待整體 MC/DC 完成。
2. 分離生成器、執行觀察器、候選與證據驗證器；生成器的成功自述不能當成證明。最後的獨立評估器另行處理未參與生成的資料。
3. 採多策略生成；SMT 不支援時改用實際執行搜尋，建模失敗不等於不可行。
4. 第一階段就建立 Oracle；保留短路、例外與迴圈語意，缺失值不得補成 False。
5. 有限域窮舉與有預算搜尋分開；耗盡預算不等於 UNSAT。
6. 以控制案例、多函式自動化與真實專案整合三層驗證，避免用單一成功範例代表整個系統。

MC/DC 描述結構證據；Mutation 描述指定 fault set 下的挑戰結果。原始程式輸出形成的回歸斷言只證明行為差異，不能證明業務需求正確。真實錯誤能力需要另外使用未參與生成的 bug-fix pairs 驗證。

文獻依據如下；文獻支持問題設定，不代表本系統已完成：

- Inozemtseva and Holmes, *Coverage Is Not Strongly Correlated with Test Suite Effectiveness*, ICSE 2014：[DOI](https://doi.org/10.1145/2568225.2568271)。
- Whalen et al., *Observable Modified Condition/Decision Coverage*, ICSE 2013：[作者版](https://greg4cr.github.io/pdf/13omcdc.pdf)。結構條件被觸發後，影響仍可能無法傳至觀察輸出。
- Meng, Gay, and Whalen, *Ensuring the Observability of Structural Test Obligations*：[作者版](https://greg4cr.github.io/pdf/18omcdc.pdf)。
- Just et al., *Are Mutants a Valid Substitute for Real Faults in Software Testing?*, FSE 2014：[作者版](https://homes.cs.washington.edu/~rjust/publ/mutants_real_faults_fse_2014.pdf)。Mutation 與真實錯誤評估需區分。
- Barr et al., *The Oracle Problem in Software Testing: A Survey*, IEEE TSE 2015：[典藏頁](https://discovery.ucl.ac.uk/id/eprint/1471263/)。
- 既有 IFL-MCDC 論文與實作是工程起點；功能完成度以程式與可執行驗證為準，不以 README 或註解中的測試名稱為準。

## 3. 系統架構

```mermaid
flowchart TD
    A[原始碼／輸入域／既有測試／Oracle] --> B[能力檢查與 AST 分析]
    A --> OR[Oracle Registry：版本與來源]
    B --> C[Decision／Condition／Obligation Graph]
    C --> LA[迴圈 A：未覆蓋 obligation]
    C --> MR[Mutant Registry：位置群組分割]
    MR --> GM[Guidance Mutants]
    MR --> HM[Held-out Vault：生成器不可存取]
    LA --> G[可選策略介面：一次實驗固定設定]
    LB[迴圈 B：Challenge／RIPR／補強] --> G
    G --> CP[Candidate Pool：尚未接受]
    CP --> X[隔離執行與差分觀察]
    X --> V[候選與證據驗證器：Pair／Oracle Verdict／Replay]
    OR --> V
    V -->|有效 Pair 或 Killing Evidence| AT[Accepted Test Suite：附接受理由]
    V -->|未接受且仍有預算| CP
    X --> ES[Evidence Store：Trace／Pair／Mutant／Oracle]
    V --> ES
    AT -->|結構階段結束或達預算| V0[第一次凍結：共同 MC/DC Baseline V0]
    V0 --> LB
    V0 --> BM[各比較方法：各自從同一 V0 開始]
    GM --> LB
    GM --> BM
    ES --> LA
    ES --> LB
    AT -->|各方法完成補強| F[第二次凍結：各方法 Suite 與 Oracle]
    BM --> F
    F --> H[獨立評估器]
    HM --> H
    REAL[Real Bug-Fix／獨立 Properties] --> H
    H --> O[前端呈現／Gap Map／Evidence Report／pytest Replay]
```

| 核心 | 工作 | 限制 |
| --- | --- | --- |
| 生成器 | 重用、變形、邊界探索、SMT、搜尋、LLM、Complement | 不自行宣告成功、不可行或 Oracle 正確 |
| 執行觀察器 | 隔離執行、輸出與例外、逐次 decision 紀錄、差異比較 | 不推定未觀測值及因果關係 |
| 候選與證據驗證器 | 生成過程中檢查輸入、pair、斷言與重播一致性 | 不只讀取生成器的 success 旗標；不稱為獨立實驗驗證 |

**獨立評估器**僅在套件凍結後評估 held-out、bug-fix 與獨立 properties。它不參與選候選、改 Oracle 或選停止時機。圖中的前端負責操作與呈現，研究核心是生成、接受規則與證據。

共用儲存不表示共用同一集合：Candidate Pool 保存尚未接受的候選；Accepted Test Suite 只含具有 pair 或有效 killing evidence 的測試；Evidence Store 保存成功與失敗的觀察資料。未接受的候選不能計入正式套件覆蓋率或 held-out 分數。各比較方法使用各自的 Candidate Pool 與 Accepted Suite 版本，不得互相取得其他方法產生的測試；共用的是固定 V0 與規格。

圖呈現實驗比較模式：先凍結 V0，再由各方法各自補強。V0 可以是預算內取得的部分 MC/DC，不要求 100% 才可實驗；必須保留未覆蓋清單。產品運作模式仍可交錯執行雙迴圈，但若持續改變基線或 Oracle，不能直接當成固定 V0 的公平比較。

正式隔離需包含逾時、資源限制、工作目錄與程序清理。本機可信控制案例的 subprocess 不是不可信程式安全沙箱。

能力檢查分開標示可執行、可追蹤、可取得 MC/DC 證據、可精確符號建模。優先支援整數、布林、巢狀條件、early return、區域變數及複合條件，再逐步擴充有界迴圈、例外、純 helper calls、字串、有限浮點輸入及簡單容器。每項擴充都需語意保持與負向測試。I/O、外部狀態、反射、自訂真值及副作用條件需 adapter 或明確標為 Unsupported／Unknown。

## 4. 證據模型

| 物件 | 必要資訊 |
| --- | --- |
| SourceVersion | source hash、入口、相依版本、輸入規格版本 |
| Decision／Condition | source version、AST span／path、expression、局部顯示 ID |
| Obligation | decision、condition、MC/DC variant、方向視圖、證據狀態 |
| TestCase | 輸入、來源、seed、合法性、執行狀態、Oracle version |
| DecisionEvent | test、decision、呼叫／迭代序號、實際值與推導值分欄、決策結果 |
| IndependencePair | 兩個 test/event refs、目標 condition、驗證方式、replay refs |
| Mutant／FaultRelation | AST span、operator、source hash、split、有效性、與 obligations 的多對多關係 |
| ComparisonEvidence | 原／變異執行 refs、reach、infection、output difference、assertion result |
| RunManifest | 策略、預算、版本、seed、停止原因、產物 hash、執行環境 |

D1、D2 只是版本內名稱；跨版本以 source hash 與 AST 位置追溯。BoolOp mutation 可能對應多個條件。靜態相關不等於該 obligation 單獨造成 kill。

## 5. MC/DC、短路與接受規則

預設採 **unique-cause MC/DC**：兩個有效 decision events 的目標條件與 decision 皆翻轉，其他原子條件真值相同。每個 pair 保存兩端輸入與事件。無狀態函式的 F2T／T2F 是同一 pair 的方向視圖，不算兩份獨立成功。Masking MC/DC 若加入，需另行實作與報表，不能暗中放寬規則。

短路未執行條件保留 Unknown。對確認為純且可求值的表達式，可在隔離狀態快照上取得邏輯真值，標示 derived，不得假稱實際執行。求值失敗或可能有副作用時不能填值。此為明確聲明的邏輯值分析模式，不是認證工具的覆蓋結論。

while 每次評估分開記錄，不將最後一次值回填先前事件。pair 使用不同 test 的特定 events，不任意合併不同迭代值。

迴圈 A 選擇未覆蓋目標，重用測試或生成候選，候選與證據驗證器同時確認 pair 兩端；允許兩個新測試原子性加入。未配對候選可在預算內保留，不能只接受單一候選立即增加 coverage 的情況。

迴圈 B 對已覆蓋目標執行 guidance mutants、診斷缺口、生成補強。候選需合法、在原程式通過固定 Oracle、在 mutant 違反相同 Oracle並可重播，才記為 assertion kill。保留既有有效證據；接受理由為新增 pair 或錯誤揭露。已達預算或連續無進展時保留 survivors。

精確模型可搜尋 `Domain(x) AND Observable(P,x) != Observable(M,x)`。不精確模型的 UNSAT 不得排除實際輸入。補強可以改變到達路徑和非局部參數；RIPR 不完整仍可搜尋最終輸出差異。

## 6. RIPR 與 Oracle

| 階段 | 所需證據 |
| --- | --- |
| Reach | 變異位置到達，或可信語意模型確認子式被執行；僅到達同一行未必足夠 |
| Infect | 相同前置狀態下，變異位置的值／狀態出現差異 |
| Propagate | 差異傳至已宣告的觀察輸出 |
| Reveal | 固定 Oracle 在原程式 PASS、mutant FAIL |

診斷單位為 test × mutant × oracle × source。缺少證據為 Unknown；未到達時後續為 N/A。保留逐測試結果後再彙整最佳階段與分布。進展需超過先前最佳證據，不能只要 reach=true 就重設耐心。

Oracle 來源包含需求／契約、人工確認、可信參考實作、property／metamorphic relation，以及原始輸出形成的 characterization oracle。最後一種標為行為差異證據。LLM assertion 需要來源與驗證，不直接當成需求。

`output_different` 與 `assertion_killed` 分開：數值不同但兩者都通過 `isinstance(result, int)`，仍有 Oracle gap。例外可作宣告的觀察結果；未預期執行錯誤、逾時和工具錯誤不自動計入 kill。

## 7. 狀態與搜尋保證

| 維度 | 狀態 |
| --- | --- |
| 結構 | Uncovered／Covered／Unknown／Infeasible-with-proof |
| mutant 有效性 | Valid／Invalid／Unresolved；另存域內等價證據 |
| 挑戰 | Killed／Survived／Not-evaluated／Execution-error／Timeout |
| 停止 | Completed／Budget-exhausted／Stagnated／Unsupported／Tool-error |

Covered–Effective 需綁定 obligation、suite、oracle、source、fault set；相關且已確認非等價的有效挑戰須非空、全部 killed、沒有未決。已知非等價 survivor 為 Covered–Weak；只有未決或空集合則為 Covered–Unknown。

不能因 mutant 活著就推定等價。報告列出生成數、有效數、域內等價數、未決數及評分分母，不能默默排除 survivors。

**有限域模式**：完整列舉輸入、原／變異程式皆確定且終止、觀察規格固定、所有比較完成，才可聲明此域與觀察規格內無區分輸入。這不是全域等價或一般 Python 完整性保證。

**有預算搜尋模式**：記錄候選、執行次數、時間及 SMT／LLM 成本，未找到答案為未解決。窮舉驗證成本另外列出，不當成搜尋器免費取得的資訊。

本輪先以完整有限輸入清單建立可核對答案，同時用較小候選預算檢查搜尋。之後才加入較大域及真實專案。

## 8. 實驗設計與驗收

實驗軸：general；baseline／reproducibility；主要風險為過度宣稱與不公平比較。

| 層次／主張 | 所需證據 | 驗收與限制 |
| --- | --- | --- |
| A：判定規則可靠 | pair、短路、迴圈、Oracle、停止狀態的正負向控制案例 | 契約檢查通過；生產程式缺陷另列 |
| B：跨函式自動化 | 固定多結構語料、通用生成器、逐函式結果與失敗 | 沒有函式名稱特例，流程可重播；成效如實呈現 |
| C：完整產品與外部效度 | API／UI／儲存／pytest、未碰過的專案與 bug-fix pairs | 真實整合驗收，不以 B 取代 |

執行前固定語料、域、operators、split、seed、候選及新增測試上限、Oracle，保存 manifest hash。所有函式及失敗皆納入報告。執行後改設計需版本化，不能依 held-out 結果反覆調整。

guidance／held-out 依 AST 位置群組切分，同位置 sibling mutants 不跨組。Registry 保留分割 manifest；生成器只能取得 guidance，held-out 留在 evaluator 管理的封存集合。held-out 僅在所有方法的 suite 與 Oracle 凍結後執行，不回饋生成器。相同函式上的 held-out 只檢查未參與生成的人工錯誤，跨專案能力需額外資料。

兩次凍結皆保存 source、domain、Oracle、suite 與證據版本：第一次為共同結構基線 V0，各補強方法收到相同副本；第二次為每個方法的最終 suite。任何 Oracle 補強必須獨立成實驗因子；比較輸入策略時固定 Oracle，避免把斷言變強誤算為輸入策略收益。

首輪比較結構基線、隨機候選、邊界候選、突變位置引導搜尋。方法共享相同結構起點、輸入域、Oracle、候選上限、測試增量上限及接受規則；這只比較候選順序策略，不冒稱完整 IFL／LLM／SMT 的比較。真正接入後再增加 Z3、Direct Mutation-guided、RIP-guided IFL、LLM-enhanced IFL 等獨立設定及消融；Boundary 與 Z3 不是同一方法，若混合需另列策略與預算分配。共用生成器是策略介面，不是每次同時啟用所有方法。RIPR 若只診斷，不宣稱已證明 RIPR 引導生成的優勢。

指標包含有效 pairs／obligations、guidance／held-out kill counts、域內等價／未決、補強輸入數、候選數、執行成本、輸出差異／assertion kill、重播一致率。多 seed 列出各次結果與平均範圍，未做檢定不稱顯著。

基線已殺死的 faults 不算新增收益。held-out 沒有提升或不及隨機也照實列出；系統完成度與策略優越性分別判定。「對未見錯誤也展現可重現的揭露能力」是待驗證主張，只有實測支持時才能使用，不能由架構圖直接推出。

## 9. 現有系統差距與開發順序

| 現有部分 | 可用基礎 | 待補足 |
| --- | --- | --- |
| `ifl_mcdc/layer1/` | AST／條件分解／覆蓋模組 | 短路語意、逐次事件、嚴格 pair 與版本證據 |
| `layer2/`、`layer3/` | SMT／候選／回饋 | 多策略統一預算、候選池、工具失敗狀態 |
| `ifl_mcdc/orchestrator.py` | IFL 調度 | 共用證據池、挑戰排程、Oracle、輸出保存 |
| `ifl_api/` | 工作提交與查詢 | 證據持久化、取消／逾時、隔離 |
| `mynsn/` | 環境／版本／執行操作 | obligation 詳情、Gap Map、追溯與匯出 |

現有 probe 預先求值複合條件、將 while 條件提升到迴圈外；現有 coverage 對缺失條件的處理也需核對。本階段只重現與記錄，不修原始實作。完整 mutation engine、雙迴圈 evidence store、held-out evaluator、pytest 匯出及完整專案層級的真實 bug-fix 驗證目前不能列為完成；本輪僅完成 BugsInPy 控制邏輯切片驗證。

| 階段 | 交付 | 出口條件 |
| --- | --- | --- |
| V：本次驗證 | 規格、獨立驗證器、固定語料、結果、原始檔 hash | A／B 實測，區分未實作與不通過 |
| P0：可信底座 | 語意保持、逐次事件、最小 Oracle、嚴格 pair、狀態 | 控制及負向案例通過 |
| P1：雙迴圈 | mutant、差異、候選池、多策略、證據持久化 | 自動分析至補強重播 |
| P2：產品 | API／UI、取消／重試／預算、pytest／報告 | 可操作、匯出可執行 |
| P3：擴充 | 語法 adapter、property、bug-fix、跨專案 | 適用範圍對應的驗證 |

V 是獨立原型，不代表 P0–P3 完成。原始碼修改留待後續獲授權的實作階段。

## 10. 產品流程與重現要求

使用者選程式及入口、設定域／Oracle／策略／預算、檢視能力檢查、執行、查看結構與有效性缺口、追溯 pair／fault／assertion、匯出 pytest 與證據報告。Gap Map 顯示 Uncovered、Infeasible-with-proof、Covered–Weak、Covered–Effective、Covered–Unknown；百分比需附分母、排除項與版本。

示範至少包含成功補強、預算耗盡仍存活、弱 Oracle、不支援能力四種結果。保存原始碼與語料 hash、輸入域、mutant split、凍結套件、pair refs、預期輸出及環境。LLM 另存 prompt／response／模型與參數，seed 本身不保證重新生成一致。

區分重播凍結測試與重新生成相同測試。獨立 replay 直接執行未插樁的原／變異程式與固定 Oracle，不只讀第一次快取。

本輪產物位於 `validation/ifl_v2/`。實測結論以 `artifacts/report.md` 和 `artifacts/report.json` 為準，本文件中的目標不是測試結果。

## 11. 專題敘述

> 本專題建置 IFL-Test 智慧測試生成與補強平台，以 MC/DC obligations 串接結構覆蓋、錯誤挑戰與 Oracle 證據。系統透過多策略生成及實際執行回饋，補足尚未覆蓋的決策條件，並為已覆蓋但仍有錯誤揭露缺口的測試生成補強案例。每項接受結果均保存可重播證據；未支援、預算耗盡與不可行證明分別呈現。系統可信度以已知答案控制案例、自動化多函式驗證和獨立真實錯誤評估逐步建立，成效依已宣告的輸入域、Oracle 與 fault set 報告。

## 12. 本輪驗證紀錄（2026-09-19）

已完成獨立有限域原型的第一輪執行，詳見 [實驗報告](validation/ifl_v2/artifacts/report.md) 與 [重現說明](validation/ifl_v2/README.md)。這是 V 階段的部分機制驗證，不能將結果歸因於尚未接入的生產 IFL、SMT、LLM 或 RIPR 引導策略。

- 12 類合成函式、293 個有限域輸入、46 個 mutants；3 個 seeds、3 種候選排序策略。
- 17 項契約檢查通過，75 組 pair 重驗，510 次凍結觀察重播均一致。
- 26 個條件中取得 25 個有效 pair；短路除法案例的另一條件保留未覆蓋，沒有以缺值補成成功。
- guidance 補強有效，但所有方法在本輪的 held-out 新增揭露數皆為 0。因此尚無「補強提升未見錯誤揭露能力」的證據。
- 重現原始系統 4 項缺陷：短路副作用、while 條件未重算、缺失非目標條件仍判覆蓋、先前 decision event 被回填覆寫。
- 57 個既有 tracked 檔案 SHA-256 前後一致；原始系統程式未修改。

後續先處理可信執行與覆蓋判定，再驗證局部變數依賴、跨路徑與 Oracle 補強。若依這輪結果改進策略，需另行封存新的評估資料；此輪 held-out 已被觀察，不能繼續當作未見資料。BugsInPy 控制邏輯切片已於 13.2 節驗證，完整專案層級重現仍待執行。

## 13. IFL 整合測試紀錄（2026-09-19）

已完成 IFL 最小整合測試，詳見 [IFL 整合報告](validation/ifl_integration/artifacts/report.md) 與 [重現說明](validation/ifl_integration/README.md)。實驗直接呼叫現有 `IFLOrchestrator.run()`、Z3、prompt、sampler 與 acceptance gate；以實驗 adapter 提供可信執行與 pair 驗證，不修改生產程式。

- 共 36 個 subject × seed 執行單位：30 次完成、3 次因 Z3 converter 不支援除法而失敗、3 類因字串／浮點／list 輸入標為不支援。
- IFL 實際呼叫 SMT 336 次、Mock 模型介面 183 次；457 次凍結觀察獨立重播皆一致。
- 新增首次使用的 `six_way_gate` 與 `shipping_rule` 合成語料。Targeted 在 guidance 上增加揭露，但三種方法仍未增加 held-out 揭露。
- 本輪證明 IFL → 候選驗證 → V0 → guidance 補強 → 套件凍結 → held-out 評估的介面可接通。使用的是 repository 既有 `MockLLMBackend`，尚未驗證真實 LLM 或線上 API。
- 57 個既有 tracked 檔案的 SHA-256 前後一致。

因此，下一階段不需要再改主架構。工程優先順序是把實驗 adapter 已驗證的執行與 pair 規則落入 P0，補齊除法及輸入型別能力，再使用另外封存的真實專案與 bug-fix pairs。線上 LLM 只在需要評估 LLM 策略時加入，並作為獨立實驗因子。

### 13.1 真實 LLM 小規模檢查

另以 OpenAI `gpt-4.1-mini`、temperature 0、seed 7 執行 `masked_value`、`six_way_gate`、`shipping_rule`。三個案例都完成 IFL 並取得全部條件的獨立驗證 pair；共呼叫 API 8 次，使用 6,133 prompt tokens 與 156 completion tokens，15 次凍結觀察重播皆一致。

相同 seed 下，真實模型與 Mock 的 guidance／held-out mutation 揭露數相同；真實模型在兩個案例的 V0 各多 1 個測試。此結果支持真實 LLM API 可以接入現有流程，尚不支持真實模型比 Mock 更有效。完整數據見 [真實 LLM 測試報告](validation/ifl_integration/artifacts/real_llm/report.md)。

### 13.2 BugsInPy 真實錯誤切片檢查

另從 BugsInPy 選取 7 組真實 bug-fix patches，保留其中適用於目前 IFL 整數／布林能力的控制邏輯，建立可執行切片。每組使用 3 個 seeds；生成與補強階段只執行 fixed 版本及 guidance mutants，所有方法的套件凍結後才執行 buggy 版本。commit ID 與 patch SHA-256 均保存於 protocol。研究者製作切片時已讀過補丁，因此這是回溯性切片測試，不能稱為前瞻性盲測。

- 21 次 IFL baseline 全部完成；19 次取得完整 MC/DC，2 次保留 1 個未覆蓋條件。本輪 baseline 使用 MockLLMBackend，並非真實 LLM 的跨專案評估；IFL 共呼叫 SMT 23 次、Mock 17 次。
- V0 在 21 次執行中揭露 11 次；補強後 Random 16 次、Boundary 15 次、Targeted 16 次。同一錯誤的不同 seed 並非獨立錯誤：按 7 個補丁計，所有方法都是 5/7 → 6/7。
- `Random` 是隨機候選排序，仍用 guidance mutant kill 作為測試接受條件；`Targeted` 是變異位置附近排序，並非完整 RIPR 或 LLM 引導。Random／Targeted 各用 26 次候選查詢、增加 7 個測試；Boundary 用 31 次查詢、增加 6 個測試。
- 排除 youtube-dl 與 keras 兩個較易簡化失真的切片，5 個補丁 × 3 seeds 仍為 Random／Targeted 9/15 → 12/15、Boundary 9/15 → 11/15。這是敏感度分析，不是新的封存驗證。
- 固定版與錯誤版共 82 個觀察由獨立程序重播，失敗 0；57 個受保護的既有程式檔案維持不變。
- 結果支持「mutation-gated 補強可增加這組切片的錯誤揭露數」；補強後新增揭露的獨立補丁只有 1 個。Targeted 未勝過 Random，因此不支持 IFL 引導策略優於隨機候選排序。

這項證據強於自製 mutants，但仍不是完整 BugsInPy 專案重現，也不是嚴格封存的前瞻性評估；不能據此宣稱對任意真實專案有效或具有統計顯著優勢。完整數據與限制見 [BugsInPy 切片報告](validation/ifl_integration/artifacts/real_bugs/report.md)。

### 13.3 完整專案回歸前置驗證

已從 BugsInPy 取得完整 Git 歷史，固定到指定 commit，並在未修改的原始專案上重播 3 個專案、4 個修補行為：Tornado 9、Tornado 14、Tqdm 1、PySnooper 3。四個案例均為 fixed 版通過、buggy 版失敗，commit 亦與 BugsInPy metadata 相符。完整結果見 [完整專案回歸報告](validation/ifl_integration/artifacts/full_projects/report.md)。

這項結果只證明 benchmark 版本、執行環境與 bug 行為可重現，還不證明 IFL 能直接測試完整專案 API。目前四個案例均超出 IFL 的 bounded int/bool `target` 函式介面，分別需要容器與 `None`、class state、iterable/custom class、檔案 I/O。後續完整專案 IFL 成效驗證的必要入口，是完成型別契約、module/class adapter、狀態重設與 I/O Oracle，並在新封存的 bug-fix pairs 上重新比較 IFL、Random 與 Boundary。

### 13.4 P0 真實模組執行期契約

P0 已將最小執行期能力納入 `ifl_mcdc` 與 API：可指定模組名稱與匯入路徑、在原始 package context 載入插樁模組、以 dotted callable 呼叫入口、以 reset hook 清除每次測試的已知狀態、以有限 `domain_values` 生成列舉輸入，並支援「建構子欄位 + instance method」形式的單步呼叫。每次執行另保存 return／exception observation，供後續 Oracle 與重播使用。

`validation/ifl_integration/test_runtime_adapter.py` 已驗證有限字串域、狀態重設、class factory／method，以及完整 Tqdm package 的相對匯入與 `tenumerate` 呼叫，共 6 項斷言通過；既有 IFL adapter regression 10 項斷言通過，30 個既有 IFL 整合單位仍可重播完成。這證明 IFL 已能在真實 Python 模組脈絡中執行，不等於已能自動生成完整專案的複雜測試情境。

目前 API 的 `source_code` 仍是單一檔案上傳；`runtime_import_paths` 僅能引用執行環境中已存在的依賴或 checkout，不能把完整專案目錄傳入 job。因此 P2 需加入受控的 repository／archive input 與隔離執行，才可把本地端完整模組能力提供給前端使用者。

下一個 P1 入口是 scenario adapter：將容器、`None`、custom class、檔案 fixture 與多步狀態變化表述為可建立、可重設、可觀察的測試契約；其中 I/O 案例必須先有明確 Oracle。完成後以**新封存**的完整 bug-fix pairs 比較 IFL、Random 與 Boundary。已在 13.3 觀察過的四個案例只能用於工程回歸，不能再做為盲測成效結論。

### 13.5 完整專案 scenario 與 fixed-first 檢查

已實作通用 `runtime_scenario_builder` hook。builder 接收插樁後的模組與 primitive test case，回傳受控 callable、參數、Oracle 與 cleanup；因此容器、自訂 progress class、多步 class state 與暫存檔案不必混入 MC/DC／SMT 的核心資料模型。runtime adapter 亦修正 package 載入順序：以 project root 而非 package 子目錄作為 import path，並先初始化 parent package，避免 stdlib 名稱遮蔽與 `__init__` 的循環匯入。

[完整專案 scenario 報告](validation/ifl_integration/artifacts/full_projects_ifl/report.md) 中 5 個已知 BugsInPy cases 均為 fixed `return`、buggy `exception`。這是完整模組執行、狀態清理與 Oracle scenario 的回歸證據；五個 case 都已參與 adapter 開發，不作獨立成效估計。

另選取當時尚未執行錯誤版的 Tqdm-5，先只在 fixed commit 建立並凍結兩個 `mode` 情境，再首次執行 buggy commit。`disabled` 情境為 fixed `return`、buggy `exception`，結果保存在 [fixed-first 報告](validation/ifl_integration/artifacts/heldout_tqdm5/report.md)。此一案例支持系統可重播揭露一個未執行過的完整專案錯誤；suite 的輸入語意取自該 benchmark 的公開測試名稱，且只有一個 pair，不能推論錯誤揭露率或 IFL 優於 Random／Boundary。

現有 `IFLOrchestrator.run()` 也已在 Tqdm-5 fixed module 自動執行，產生 6 個候選且包含 `disabled` mode；完整結果在 [自動 IFL runtime 記錄](validation/ifl_integration/artifacts/auto_tqdm5/report.json)。該 source 的 SMT converter 遇到 `None` 常數時會將 1 個 gap 記為 `SMT_UNSUPPORTED_SKIPPED`，不再中止整份 job。因為這項自動執行發生於錯誤版已觀察後，它是回歸檢查，不可重算為 held-out 成效。

截至本版，系統「可執行完整 Python 專案情境並留下可重播證據」的目標成立；「在固定預算下，IFL 對未見完整專案錯誤優於基線」尚未成立。前者有 5 個整合回歸、1 個 fixed-first pair 與既有 7 個真實錯誤切片支持；後者需要多個未參與 adapter 或策略設計的完整 bug-fix pairs、共同 V0、固定預算與 Random／Boundary 比較後才可作結論。

### 13.6 Fixed-first 完整專案候選比較

新增 Tqdm-2 與 Luigi-32 兩組未先執行 buggy commit 的 pair。每組先在 fixed commit 產生並凍結 IFL、Random、Boundary 三種 suite，再以相同候選上限 6、seeds 7／19／43 執行 buggy commit。完整記錄見 [候選比較報告](validation/ifl_integration/artifacts/heldout_comparisons/report.md)。

兩個 pair 的三種方法均為 6/6 detected，沒有 IFL 相對 Random 或 Boundary 的提升。這支持 fixed-first runtime replay 與 scenario 契約可運作，但不支持 IFL 候選生成優於基線。Tqdm-2 的 Oracle 是 fixed-version `format_meter` characterization output；Luigi-32 的 Oracle 是 unhashable Task parameter 建構結果。兩者皆為小有限候選域，不可據此估計一般錯誤揭露率。

程式檢查也確認 production `ifl_mcdc` 尚未包含 mutant registry、guidance-mutant loop、RIPR 診斷或 enhancement acceptance gate。因此這一節是候選生成比較，**不是** mutation-guided IFL 補償效果實驗。後續實作優先順序為：將這四項 Loop B 能力接入 production，保存 original／mutant／Oracle 證據，然後建立新封存的跨專案 pairs 重新比較；本節已觀察的 Tqdm-2 與 Luigi-32 不再用作未見評估資料。

### 13.7 Production Loop B 機制控制實驗

production `IFLOrchestrator` 已加入可選的 Loop B：從原始碼建立小型比較／布林運算子 mutant registry，依序切分為 guidance 與 held-out；只有同一輸入在 original 與 guidance mutant 的回傳值或例外型別不同時，才會將該輸入收錄為 `loop_b_killing` 補強測試。對單純比較式，系統優先以既有 baseline case 替換變異邊界值，再使用固定預算的 random fallback。suite 完成後，held-out mutants 才會執行，且不會參與候選生成。

[Loop B 控制實驗報告](validation/ifl_integration/artifacts/loop_b/report.md) 使用 seed 7、2 個 guidance mutants、1 個 held-out mutant、每個 survivor 8 個候選。baseline 為 6 筆；兩個 guidance mutants 均各接受 1 筆可重播 killing test。新版 parser 也在建立 mutant registry 前，從 `return`／assignment／conditional expression 建立獨立的 output-boundary frontier；本例另外接受 `y=0` 與在 `x<=0` 路徑上的 `z=0`，補強後 suite 為 10 筆。held-out `z>0 → z>=0` 結果為 1/1；其差異輸入來自原始碼 `return z > 0` 的靜態 boundary obligation，而不是 held-out mutant 的內容。

此版本尚未實作完整 RIP/RIPR 感染與傳播分類，也未具備足夠多的封存跨專案 pair。因此系統目前可宣稱「具備 mutation-guided 與 source-boundary-guided 補強及證據保存機制」，不可宣稱「固定預算下對未見錯誤優於 Random／Boundary」。下一個成效實驗必須在新增、封存的完整專案 pairs 上，對 IFL、Random、Boundary 使用相同 V0、相同 mutant split、相同候選預算與多個 seeds，比較 held-out mutation score、真實 bug-fix detection 與成本。

### 13.8 完整驗證批次結論

本輪已完成的產物彙整於 [完整驗證報告](validation/ifl_integration/artifacts/full_validation/report.md)。其中 production synthetic integration 完成 33 次執行、457 次 replay 全數通過；BugsInPy 控制邏輯切片完成 7 pairs × 3 seeds，82 次 fixed／buggy replay 全數通過；另有 4 個完整專案 fixed／buggy replay case 可區分。這些結果支持 IFL 系統可執行、保留 evidence、建立測試套件並重播真實錯誤行為。

在真實錯誤切片中，random 為 11→16／21、boundary 為 11→15／21、targeted 為 11→16／21；對 7 個 pair 的 unique detection 分別為 5→6、5→6、5→6。兩個 fixed-first 完整專案 pairs 則三種方法皆為 6／6 detected。故截至本版，證據支持補強流程可增加部分錯誤揭露，但**不支持** IFL／targeted 相對 Random 或 Boundary 具有整體優勢。切片屬讀過補丁後的回溯性資料；完整專案 pairs 樣本小且過於容易，均不能取代封存盲測。

下一個唯一能回答「IFL 是否有效且優於基線」的實驗，是新增、未參與系統或 scenario 設計的跨專案 fixed／buggy pairs：先僅在 fixed 版以共同 V0、相同 seeds、相同候選與 suite 預算產生並凍結三種 suite；再一次性開啟 held-out mutants 與 buggy 版，報告 held-out mutation score、bug detection rate、suite size、候選查詢數及跨 pair 平均與變異。

### 13.9 State Contract Registry 與 Loop B 共用決策層

為避免每個 stateful historical bug 各自複製設定、比較流程與接受規則，系統已將三項共用能力拆開：`CandidatePlanner` 負責依固定預算排列 boundary 與 fallback candidates；`EvidenceGate` 統一 original／mutant 差分、domain reject 與 Oracle exception 的判定語彙；`StateContract Registry` 保存 pair、fixed／buggy commit、狀態欄位和值域、scenario builder、boundary cases、witness 與 Oracle。Registry 只描述案例，不接觸 buggy 執行結果；共用 runner 負責 fixed-first 執行、版本檢查與重播。

Tqdm-3 與 Tqdm-6 已遷移為首批 registry contracts。遷移前後的 4-state fixed／buggy witness 保持一致，既有 Loop B 控制實驗也維持 baseline 6、accepted 4、held-out 1/1。共用 evaluator 可自動對所有已註冊 contracts 執行 full IFL、Loop-A-only、Random 與 Boundary，不再需要每個案例新增一份比較主程式；結果見 [State Contract 評估報告](validation/ifl_integration/artifacts/state_contracts/report.md)。

採用嚴格 Pair Evidence Gate、移除未形成 independence pair 的初始候選並對齊候選執行上限後，Tqdm-3 與 Tqdm-6 在 30 seeds 下均為 full IFL 30/30、Loop-A-only 30/30、Random 20/30、Boundary 0/30。四種方法每 run 平均都使用 4.93 個候選；平均 suite size 依序為 3.00、3.00、2.80、2.00，差異來自 PASS／去重後沒有強制填滿 suite。現有 Loop B 在這兩例沒有新增錯誤揭露，因此不得把 30/30 歸因於 mutation-guided compensation。

Registry 隨後加入 Tqdm-9 數值邊界與 output-difference Oracle；7 個有限輸入中有 9.995、99.95、999.95 三個 fixed／buggy 差異點。初版契約使用 `abs()`，因 SMT converter 不支援函式呼叫而使 coverage 為 0；在正值有限域內改成等價的直接比較後，Loop A 可正常求解。scenario observation 也改為同時保存 state-model result 與真實 API output，使 original／mutant 差異不會在 adapter 中遺失。

證據分成三層：`MUTANT_SENSITIVE` 表示候選造成 predicate／內部狀態感染，`OUTPUT_DIFFERENT` 表示差異已傳播到可觀察輸出，`ORACLE_KILLED` 表示已有可執行 Oracle 在 Original PASS、Mutant FAIL。若穩定輸出差異可生成 snapshot assertion，且重新執行確認 Original PASS、Mutant FAIL，提升為 `REGRESSION_ORACLE_KILLED`；由獨立 property 或規格契約判定者才是較強的 `SPEC_ORACLE_KILLED`。回歸 assertion 只能保證與 Original 行為一致，不能單獨證明業務規格正確。

30 seeds 的 Tqdm-9 historical fixed/buggy pair 重播結果為 Loop-A-only 26/30、IFL Differential 28/30、IFL Regression-oracle 28/30、Random 22/30、Boundary 28/30。這裡的分母 30 是 seed runs，不是 30 個 Guidance 或 Held-out Mutants；因此它屬於單一 Real Bug-Fix pair 的重複生成／重播結果，不能引用為 held-out mutation score。IFL Regression-oracle、Random 與 Boundary 依每 seed 配對使用相同候選預算，平均為 4.77；IFL 與 Boundary 平均 suite size 為 2.03。Loop B 相對 Loop A 新增 2 次歷史錯誤偵測、0 次退步，即 +6.67 個百分點，證明「輸出差異 → assertion 合成 → fixed／buggy 重播」補償路徑可運作；但 Boundary 同為 28/30，因此尚不能宣稱 IFL 優於 Boundary。這輪沒有足夠的獨立 Property Oracle，Specification-oracle 結果應標為 `NOT_EVALUATED`，不可填成 0。

### 13.10 多 Decision、缺口導向補強與公平評估架構

正式主流程現在建立 `MultiDecisionObligationPlanner`，為每個 function／decision／condition／direction 產生獨立 obligation，並以所有 decision matrices 的未覆蓋 gap 選擇下一個目標。SMT 不支援的語法會保留為 `UNSUPPORTED` 證據，不會被當作已覆蓋或靜默略過。

Loop A 的所有執行先進入 Candidate Pool。只有形成 strict unique-cause independence pair、Original 執行成功且兩個測試可確定性重播的案例，才會進入凍結的 Baseline Suite V0。Pair、candidate outcome 與拒絕原因分別寫入 Evidence Store，不再把所有初始 random cases 直接視為正式 suite。

Loop B 使用固定 seed 的 Mutant Split Manifest，保存 source hash、工具版本、split rule、mutant 位置、operator、原始／變異條件與 Guidance／Held-out IDs。Candidate Planner 優先以 Original Predicate XOR Mutated Predicate 找臨界 witness，再產生相鄰值與 random fallback。Evidence Gate 將結果分為 `STRUCTURAL_GAIN`、`MUTANT_SENSITIVE`、`OUTPUT_DIFFERENT`、`REGRESSION_ORACLE_KILLED`、`SPEC_ORACLE_KILLED`、`NO_NEW_EVIDENCE`、`UNSUPPORTED` 與 `ORACLE_UNKNOWN`。單純輸出差異進入 Enhanced Differential Suite；只有 assertion 合成及重播成功或規格 Oracle 明確失敗者進入 Enhanced Oracle-confirmed Suite。

`DifferentialSuiteMerger` 與 `OracleConfirmedSuiteMerger` 完全分開：前者強制定義 Differential V1 = Baseline V0 + Stable Output-different Tests；後者強制定義 Oracle-confirmed V1 = Baseline V0 + Regression-oracle Killed Tests + Specification-oracle Killed Tests。`STRUCTURAL_GAIN` 只進入 Structural Evidence View，不混入任一有效性套件。凍結後，`IndependentEvaluator` 才載入 Held-out Mutants，並分別計算 Differential Improvement 與 Oracle-confirmed Improvement；兩種 snapshot 均包含實際 test cases、Oracle version、source/suite hash、environment 與 held-out manifest。

報告分列 Output Difference Rate、Regression-oracle Mutation Score 與 Specification-oracle Mutation Score，不再合併成單一 kill rate。Evidence Store 同時保存兩個迴圈的 execution trace、Pair evidence、PAIR_INCOMPLETE、候選選擇與拒絕原因、Oracle verdict、output difference、合成 assertion、重播結果、mutant kill、timeout／unsupported 與 budget consumed。Loop B 的診斷目前標為 `Partial RIP Evidence`，只記錄 Reach、Infect 與是否傳播至可觀察輸出，不宣稱完成一般化 RIPR。Loop A 的 `UNSUPPORTED`、`INFEASIBLE`、`NO_PROGRESS`、`BUDGET_EXHAUSTED` 和 `PAIR_INCOMPLETE` 分開紀錄；未形成 Pair 且仍有預算時繼續選擇下一個 gap。完整 RIP／RIPR、真實 Bug-Fix 大樣本與硬式 subprocess timeout 保留為後續 extension；目前 `per_test_timeout` 是執行後標記的 soft timeout，不能中止永久卡住的受測程式。

API 將評估拆為兩個物件。`heldout_mutation_evaluation` 保存 fault-set manifest ID、Baseline／Differential／Regression-oracle killed mutants、valid mutant 總數及增量；只有 `total_valid_mutants > 0` 且 replay 完成時，狀態才是 `COMPLETED`，此時 killed 值可以合法為 0。沒有有效 fault set 時回傳 `status: NOT_EVALUATED`、`reason: NO_VALID_HELDOUT_FAULT_SET`，所有 ID、分母與 killed 欄位皆為 `null`。尚未提供充分規格 Oracle 時，`spec_oracle_killed` 同樣為 `null`。`real_bug_replay_evaluation` 只提供獨立批次報告索引；seed 總數、各套件成功次數與成功率存於該報告。兩種分母不得合併。

Tqdm-9 的配對結果為：26 個 seed 兩者皆成功、2 個由 Loop B rescue、0 個 regression、2 個皆失敗。Exact McNemar 雙尾檢定為 p = 0.5，因此這 30 次單一 bug-pair 實驗只支持「觀察到 +2 次、+6.67 個百分點的穩定度改善」，不支持統計顯著或跨錯誤泛化。Loop A 成功率 86.67% 的 Wilson 95% CI 為 [70.32%, 94.69%]；Regression V1 成功率 93.33% 的 Wilson 95% CI 為 [78.68%, 98.15%]。

Real Bug-Fix 流程強制 fixed-first：候選生成、Regression Assertion 合成、策略選擇、接受與停止判定僅載入 fixed version；套件凍結後才由 replay 階段載入 buggy version。逐 seed 輸出保存 Baseline／Enhanced suite ID、fixed／buggy source hash、Oracle version、generation config hash、split manifest ID、預算、環境、停止原因與執行時間。

### 13.11 Architecture／Experiment Protocol v1.0 凍結

主架構與實驗協定自本節起標記為 `Architecture v1.0` 與 `Experiment Protocol v1.0`。正式資料蒐集期間不得依觀察結果修改 Evidence Gate、Suite Merger、接受條件、Guidance／Held-out split 規則或 fixed-first 順序。任何必要修正都必須建立新版本並重新開始可比較的實驗批次，舊結果不得與新協定混算。

後續固定順序為：先以 3–5 個新 bug pairs 執行 pilot；建立非空且封存的 Held-out Mutant Set；為部分案例加入獨立 Specification Oracle；pilot 穩定後才擴展跨案例及跨專案樣本。即使結果不顯著，也保留 v1.0 協定並如實報告。

Pilot 啟動前先執行不接觸方法效果的可行性篩選，逐項保存 pair ID、篩選階段、排除原因及是否曾看過 IFL 結果。Tqdm-9 已完成 fixed-only generation、suite freeze、buggy replay、CSV、JSON 與 Markdown 的 smoke test。現有本機案例都曾用於開發或既有驗證，故不得重新標示為全新 pilot pair。目前 `real-bug-pilot-v1` manifest 維持 `DRAFT_BLOCKED`：Python 相依環境已鎖定，但工具工作樹尚未形成唯一 commit，且尚未登錄 3–5 個未觀察且通過篩選的新 pairs。在這兩項條件完成前，不執行新的正式 Loop A／Loop B pilot。

已建立 checkpoint commit `41dbf97` 並加上 `pilot-candidate-v1` tag。第一個未觀察候選 Black-17 已在 `python:3.8-slim` 隔離環境完成可行性重現：fixed 既有測試通過，buggy 以相同 `IndexError` 連續失敗 3/3 次；此過程未執行 Loop A／Loop B，也未觀察方法效果。Black-17 暫列 `FEASIBLE`，待總計 3–5 個 pairs 完成同等篩選後才建立 final freeze commit。

可行性篩選最終保留三組未觀察案例：Black-17、youtube-dl-7 與 httpie-3。三者均完成 fixed PASS、buggy 同一歷史錯誤 3/3、禁網重播、AST Decision 與 Runtime Adapter 靜態支援檢查；篩選期間均未執行 Loop A／Loop B。Ansible-8 雖能穩定重現，但 fixed target 沒有 Decision obligation，依預先條件以 `NO_FIXED_DECISION_OBLIGATIONS` 排除。Tornado-9 已出現在既有 IFL 報告中，因此以 outcome 已觀察排除。
