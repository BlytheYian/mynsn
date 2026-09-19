# IFL 完整專案情境回歸

每個 case 透過 IFL runtime scenario hook 載入插樁後的完整原始模組；fixed 必須通過，buggy 必須觸發例外。

| Case | Fixed | Buggy | Discriminates |
| --- | --- | --- | --- |
| tornado-9 | return | exception | yes |
| tornado-14 | return | exception | yes |
| tqdm-1 | return | exception | yes |
| tqdm-3 | return | exception | yes |
| pysnooper-3 | return | exception | yes |

這是執行期整合與回歸證據。四個案例先前已被用於設計 adapter，不能作為未見錯誤揭露能力的估計。
