class IFLBaseError(Exception):
    """IFL 系統所有自訂例外的基底類別"""
    pass


class ASTParseError(IFLBaseError):
    """AST 解析失敗，含語法錯誤或不支援的語法"""
    pass


class CouplingBuildError(IFLBaseError):
    """耦合圖建構異常"""
    pass


class ProbeInjectionError(IFLBaseError):
    """探針注入失敗，AST 重寫過程出錯"""
    pass


class Z3TimeoutError(IFLBaseError):
    """Z3 求解超過 TIMEOUT_MS 限制"""
    pass


class Z3UNSATError(IFLBaseError):
    """Z3 回傳 UNSAT，路徑不可達"""
    pass


class LLMSamplingError(IFLBaseError):
    """LLM API 重試全部失敗"""
    pass


class DomainValidationError(IFLBaseError):
    """測試資料違反醫療領域規則"""
    pass


class IterationBudgetExhausted(IFLBaseError):
    """IFL 迭代次數達到 max_iterations 上限"""
    pass


class CancelledError(IFLBaseError):
    """使用者主動取消 job 時，由執行期主動拋出以中止流程。

    定義在這裡（而不是 ifl_api）是因為 Loop A（orchestrator）跟 Loop B
    （mutation_feedback_module）都需要能拋出同一顆例外讓 ifl_api 接住，
    但 ifl_mcdc 不能反過來 import ifl_api（會循環依賴）。ifl_api.jobs 直接
    把這顆例外當自己的 JobCancelledError 用（import as），兩邊丟出的是
    同一顆類別，一個 except 就能同時接住。
    """
    pass
