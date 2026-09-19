# 完整專案回歸重播

每個案例直接在 BugsInPy 指定 commit 的完整專案原始碼上執行。
通過標準為 fixed 版通過、buggy 版失敗，且 commit 與 metadata 相符。
PySnooper 執行環境依賴：decorator=5.3.1, future=1.0.0, six=1.17.0, python_toolbox=1.3.2

| Case | Fixed | Buggy | 可區分 | 環境調整 |
| --- | --- | --- | --- | --- |
| tornado-9 | pass | fail | yes | collections.MutableMapping -> collections.abc.MutableMapping |
| tornado-14 | pass | fail | yes | none |
| tqdm-1 | pass | fail | yes | none |
| pysnooper-3 | pass | fail | yes | decorator, future, six, python_toolbox in validation venv |

## 與目前 IFL 的直接整合

| Case | 直接使用現有 IFL 生成器 | 原因 |
| --- | --- | --- |
| tornado-9 | no | None, string, and mapping inputs are outside the current bounded int/bool interface |
| tornado-14 | no | constructor state and a class method are outside the current target-function interface |
| tqdm-1 | no | iterable and custom progress-class inputs are outside the current bounded int/bool interface |
| pysnooper-3 | no | file-path input and filesystem output are outside the current pure target-function interface |

此報告驗證 BugsInPy 的完整原始碼版本及修補行為。現有 IFL 尚未直接對這些完整 API 生成測試；要達成此目標，需先實作具型別契約、module/class adapter、狀態重設與 I/O Oracle 的產品能力。
