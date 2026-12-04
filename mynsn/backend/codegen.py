"""自然語言 → Python 函式，給不熟悉程式的使用者用。

直接呼叫 LLM provider 的 REST API，不透過 ifl_mcdc／ifl_api——那兩邊都沒有「生成任意
程式碼」這個功能，ifl_mcdc 的 LLMSampler 是設計來輸出結構化 JSON 測試案例，不是拿來
寫函式本身的。呼叫方式比照現有 mynsn 的風格（httpx 直接打 API，不裝額外 SDK）。
"""
from __future__ import annotations

import ast
import json
import re

import httpx

_SYSTEM_PROMPT = (
    "你是一個 Python 程式碼生成助手。根據使用者的自然語言描述，寫出「一個」Python 函式，"
    "函式內要包含至少一個判斷式（if），盡量用多個布林條件以 and/or 組合——這段程式碼會拿去"
    "做 MC/DC 覆蓋率測試，條件越明確、參數型別越清楚越好，建議幫參數加上型別註解"
    "（int / bool / float）。只回傳程式碼本身，不要任何說明文字、不要 markdown code fence。"
)

_TIMEOUT = httpx.Timeout(60.0, read=60.0)


def _strip_code_fence(text: str) -> str:
    text = text.strip()
    match = re.match(r"^```(?:python)?\s*\n(.*)\n```$", text, re.DOTALL)
    return match.group(1).strip() if match else text


def _parse_json_reply(raw: str) -> dict:
    """把 AI 的回覆解析成 JSON 物件。

    AI 常把 JSON 包在 ```json 程式碼框裡，或在前後多講一兩句話；只拆 ```python 框的
    _strip_code_fence 處理不到，json.loads 會在第 0 個字元就失敗。這裡先拆任何語言標記的
    程式碼框（只有開頭沒有結尾也拆），還是不行就取第一個 { 到最後一個 } 之間的內容。
    解析失敗時把完整回覆印到後端終端機，方便判斷是被截斷還是格式錯誤。
    """
    text = (raw or "").strip()
    fence = re.search(r"```[A-Za-z0-9_-]*\s*\n(.*?)(?:\n?```|\Z)", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        first_error = exc
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError as exc2:
                first_error = exc2
    print("[mynsn] AI 回覆無法解析成 JSON：", first_error, flush=True)
    print("[mynsn] ---- AI 原始回覆開始 ----", flush=True)
    print(raw, flush=True)
    print("[mynsn] ---- AI 原始回覆結束 ----", flush=True)
    preview = (raw or "").strip().replace("\n", " ")[:80] or "（空白）"
    raise ValueError(
        f"回覆不是可解析的 JSON（{first_error.msg}，第 {first_error.lineno} 行第 {first_error.colno} 欄；"
        f"共 {len(raw or '')} 字，完整內容已印在後端終端機），開頭為：{preview}"
    )


def _validate_python(code: str) -> None:
    ast.parse(code)  # 語法有誤就丟 SyntaxError，讓呼叫端轉成友善訊息


async def generate_from_description(
    description: str, provider: str, model: str, api_key: str, base_url: str
) -> str:
    raw = await _call_llm(description, provider, model, api_key, base_url, _SYSTEM_PROMPT)
    code = _strip_code_fence(raw)
    _validate_python(code)
    return code


_SUGGEST_PARAMS_SYSTEM_PROMPT = (
    "你是需求導向的測試分析助手。你只能依據使用者提供的自然語言需求規格，將其中明確寫出的"
    "參數型別與有效輸入範圍轉成結構化資料。你看不到也不可推測受測程式的實作。"
    "需求沒有明確定義範圍時，保留該參數但省略 min 與 max，不可自行填入預設值。"
    "只回傳以下格式的 JSON，不要說明文字或 markdown code fence："
    '{"params": {"參數名": {"type": "int", "min": 0, "max": 100}}}'
    "型別只能是 int、bool 或 float；布林參數若需求沒有限制真或假，也省略 min 與 max。"
)


_PARSE_REQUIREMENTS_SYSTEM_PROMPT = (
    "你是需求規格解析器。你只能忠實整理使用者提供的文字，看不到程式碼，也禁止根據常識、參數名稱、"
    "邏輯推論或典型業務規則補寫原文未陳述的條件。需求故意殘缺是合法輸入，缺漏必須原樣保留。"
    "將需求分成 input、behavior、boundary。input 是型別與合法值域；behavior 是輸入到結果的規則；"
    "boundary 只能收錄原文明確列出的邊界案例。不得從『大於 180』自行衍生『180 失敗』或『181 成功』。"
    "同一行為規則內的 AND、OR、NOT、全部、任一、只有與否則關係必須保存在同一需求及 logic 中，"
    "不得把 OR 或 AND 的 operands 拆成獨立需求。每條需求必須附上原文逐字片段 source_quote。"
    "識別碼依出現順序使用 REQ-IN-001、REQ-FN-001、REQ-BD-001。語意不明但原文確實提到的內容放入"
    "ambiguities；不要把原文完全沒提到的規則列入 ambiguities，因為你無從知道它是否缺漏。"
    "logic 必須是 JSON 物件或 null，禁止直接填字串。單一條件使用"
    "{\"operator\":\"ATOM\",\"expression\":\"age >= 65\"}；複合條件使用巢狀 JSON，例如"
    "{\"operator\":\"OR\",\"operands\":[\"age >= 65\","
    "{\"operator\":\"AND\",\"operands\":[\"age >= 18\",\"high_risk == True\"]}]}。"
    "ATOM 的 expression 只能使用已知參數名稱、數字或字串常數、True/False，以及 ==、!=、>、>=、<、<=、"
    "+、-、*、/ 運算，不可呼叫函式。"
    "每條 behavior 需求必須填 expected：logic 成立時函式應回傳的值，以 JSON 常數表示（true、false、數字或字串）。"
    "原文描述的是是非判定（例如符合／不符合、通過／不通過、允許／拒絕）時，肯定的一方為 true、否定的一方為 false；"
    "原文寫明回傳值時照原文填。原文沒有說明結果時 expected 設為 null，並把這件事寫進 ambiguities。"
    "原文的『否則』『其他情況』規則獨立成一條 behavior 需求，logic 為 {\"operator\":\"OTHERWISE\"}，"
    "expected 為該情況的結果。input 與 boundary 需求的 expected 一律為 null。"
    "沒有邏輯運算的 input／boundary 需求將 logic 設為 null。只回傳 JSON，不要 markdown 或說明文字："
    '{"requirements":[{"id":"REQ-IN-001","category":"input","statement":"age 為整數，有效範圍為 0 到 120",'
    '"source_quote":"age 表示申請人的年齡，型別為整數，有效範圍為 0 到 120",'
    '"parameters":["age"],"logic":null,"expected":null},'
    '{"id":"REQ-FN-001","category":"behavior","statement":"65 歲以上者符合資格",'
    '"source_quote":"65 歲以上的人符合接種資格","parameters":["age"],'
    '"logic":{"operator":"ATOM","expression":"age >= 65"},"expected":true}],"ambiguities":[]}'
)


async def suggest_params_from_requirements(
    requirements: str,
    parameter_names: list[str],
    provider: str,
    model: str,
    api_key: str,
    base_url: str,
) -> dict:
    user_content = f"需求規格：\n{requirements}\n\n請對應這些參數：{', '.join(parameter_names)}"
    raw = await _call_llm(user_content, provider, model, api_key, base_url, _SUGGEST_PARAMS_SYSTEM_PROMPT)
    return _parse_json_reply(raw)


async def parse_requirements(
    requirements: str,
    parameter_names: list[str],
    provider: str,
    model: str,
    api_key: str,
    base_url: str,
) -> dict:
    user_content = f"需求規格：\n{requirements}\n\n已知參數名稱：{', '.join(parameter_names)}"
    raw = await _call_llm(user_content, provider, model, api_key, base_url, _PARSE_REQUIREMENTS_SYSTEM_PROMPT)
    return _parse_json_reply(raw)


_EXPLAIN_GAP_SYSTEM_PROMPT = (
    "你是程式測試助手。使用者會給你一個 Python 函式，以及 MC/DC 覆蓋率分析中「沒有成功覆蓋」的"
    "一組條件配對——某個條件要從 True 翻到 False（或 False 翻到 True），同時讓其他條件保持不變、"
    "使整體判斷結果跟著翻轉，但引擎沒能生成滿足這個配對的測試案例。請根據函式邏輯，用不超過三句"
    "白話中文解釋這組配對可能為什麼沒被滿足（例如：這個條件跟另一個條件在邏輯上互相牽制、數值範圍"
    "彼此衝突、根本不可能同時成立等），如果看得出有辦法讓它可能被滿足，也順便簡短建議。只回傳純"
    "文字說明，不要 markdown、不要條列、不要重複覆述題目。"
)

_STATUS_LABELS = {
    "infeasible": "已被引擎證明在邏輯上不可能達成（結構性不可行）",
    "gate_exhausted": "引擎多次嘗試生成測試案例，但都沒有通過驗證，最後放棄",
    "uncovered": "在迭代次數用完之前，引擎還沒有嘗試到這組配對",
}


async def explain_gap(
    source_code: str,
    func_name: str,
    condition_expr: str,
    flip_direction: str,
    status: str,
    provider: str,
    model: str,
    api_key: str,
    base_url: str,
) -> str:
    direction_label = "True → False" if flip_direction == "T2F" else "False → True"
    status_label = _STATUS_LABELS.get(status, status)
    user_content = (
        f"函式 {func_name}：\n{source_code}\n\n"
        f"沒有覆蓋成功的條件配對：{condition_expr}（{direction_label}）\n狀態：{status_label}"
    )
    return await _call_llm(user_content, provider, model, api_key, base_url, _EXPLAIN_GAP_SYSTEM_PROMPT)


async def _call_llm(
    content: str, provider: str, model: str, api_key: str, base_url: str, system_prompt: str
) -> str:
    if provider == "openai":
        return await _call_openai(content, model, api_key, system_prompt)
    if provider == "anthropic":
        return await _call_anthropic(content, model, api_key, system_prompt)
    if provider == "groq":
        return await _call_groq(content, model, api_key, system_prompt)
    if provider == "ollama":
        return await _call_ollama(content, model, base_url, system_prompt)
    raise ValueError(f"不支援的 provider：{provider}")


async def _call_openai(content: str, model: str, api_key: str, system_prompt: str) -> str:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content},
                ],
                "temperature": 0.3,
            },
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]


# Groq 的 REST API 跟 OpenAI 相容（同一套 chat/completions 格式），只是換一個 base URL，
# 所以請求／回應解析直接照抄 _call_openai，不需要另外寫一套解析邏輯。
async def _call_groq(content: str, model: str, api_key: str, system_prompt: str) -> str:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content},
                ],
                "temperature": 0.3,
            },
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]


def _anthropic_limits(model: str) -> dict:
    """依模型決定 max_tokens 與思考強度。

    新版 Claude（Opus 4.5 以後、各家 4.6 以後、5 系列、Fable／Mythos）預設會先思考，思考用掉的
    token 也算在 max_tokens 裡——上限太小會整個被思考吃光、一個字都沒回（stop_reason=max_tokens）。
    所以上限給 16000；需求解析是整理文字的工作，用 effort=low 讓它少想一點。
    effort 只有這些模型支援，舊模型（Claude 3.x、Sonnet／Haiku 4.5）送了會 400，不送；
    Claude 3.x 的輸出上限只有 8192。
    """
    m = re.match(r"claude-(opus|sonnet|haiku|fable|mythos)-(\d+)(?:-(\d{1,2})(?!\d))?", model or "")
    if not m:
        if (model or "").startswith("claude-3"):
            return {"max_tokens": 8192}
        return {"max_tokens": 16000}
    family, major, minor = m.group(1), int(m.group(2)), int(m.group(3) or 0)
    version = (major, minor)
    supports_effort = (
        family in ("fable", "mythos")
        or version >= (4, 6)
        or (family == "opus" and version >= (4, 5))
    )
    limits: dict = {"max_tokens": 16000}
    if supports_effort:
        limits["output_config"] = {"effort": "low"}
    return limits


async def _call_anthropic(content: str, model: str, api_key: str, system_prompt: str) -> str:
    # 思考加上較長的輸出可能超過一分鐘，讀取逾時放寬
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, read=300.0)) as client:
        resp = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model,
                **_anthropic_limits(model),
                "system": system_prompt,
                "messages": [{"role": "user", "content": content}],
            },
        )
        resp.raise_for_status()
        data = resp.json()
        # 回應的第一個區塊不一定是文字（較新的模型可能先回思考區塊），只取文字區塊接起來
        text = "".join(
            block.get("text", "") for block in data.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )
        if not text.strip():
            reason = data.get("stop_reason")
            hint = "，回應長度超過上限" if reason == "max_tokens" else ""
            raise ValueError(f"Claude 沒有回傳文字內容（stop_reason：{reason}{hint}）")
        if data.get("stop_reason") == "max_tokens":
            usage = data.get("usage") or {}
            print(f"[mynsn] Claude 回應被截斷：model={model} usage={usage}", flush=True)
            raise ValueError(
                f"Claude 的回應超過長度上限被截斷（已輸出 {usage.get('output_tokens', '?')} tokens），"
                "需求太長或模型思考太久，可以縮短需求或換模型再試"
            )
        return text


async def _call_ollama(content: str, model: str, base_url: str, system_prompt: str) -> str:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.post(
            f"{base_url.rstrip('/')}/api/chat",
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content},
                ],
                "stream": False,
            },
        )
        resp.raise_for_status()
        return resp.json()["message"]["content"]


# ── 設定頁「測試連線」：只驗證金鑰／位址有沒有效，不產生任何程式碼、不花 token ──
_TEST_TIMEOUT = httpx.Timeout(15.0, read=15.0)


# 模型清單裡不能拿來產生文字的（語音、圖片、向量、審核…），不列給使用者選
_NON_CHAT_MODEL_RE = re.compile(
    r"whisper|tts|guard|embed|dall-e|image|audio|realtime|transcribe|moderation|search|"
    r"davinci|babbage|computer-use|orpheus|playai",
    re.IGNORECASE,
)


def _chat_model_ids(provider: str, data: dict) -> list[str]:
    if provider == "ollama":
        names = [m.get("name") for m in data.get("models", []) if isinstance(m, dict)]
    else:
        names = [
            m.get("id") for m in data.get("data", [])
            if isinstance(m, dict) and m.get("active", True) is not False
        ]
    names = [n for n in names if isinstance(n, str) and n]
    if provider != "ollama":
        names = [n for n in names if not _NON_CHAT_MODEL_RE.search(n)]
    return sorted(set(names))


async def test_connection(provider: str, api_key: str, base_url: str) -> tuple[bool, str, list[str]]:
    """驗證金鑰／位址，順便回傳這把金鑰實際能用的聊天模型（給模型欄位當選項）。"""
    try:
        async with httpx.AsyncClient(timeout=_TEST_TIMEOUT) as client:
            if provider == "openai":
                resp = await client.get(
                    "https://api.openai.com/v1/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
            elif provider == "anthropic":
                resp = await client.get(
                    "https://api.anthropic.com/v1/models",
                    params={"limit": 1000},
                    headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                )
            elif provider == "groq":
                resp = await client.get(
                    "https://api.groq.com/openai/v1/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
            elif provider == "ollama":
                resp = await client.get(f"{base_url.rstrip('/')}/api/tags")
            else:
                return False, f"不支援的 provider：{provider}", []
            resp.raise_for_status()
        try:
            models = _chat_model_ids(provider, resp.json())
        except ValueError:
            models = []
        suffix = f"，可用 {len(models)} 個模型" if models else ""
        if provider == "ollama":
            return True, f"連線成功，Ollama 伺服器有回應{suffix}", models
        return True, f"連線成功{suffix}", models
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 401:
            return False, "連線失敗：金鑰無效或已過期", []
        return False, f"連線失敗（HTTP {status}）：{exc.response.text[:200]}", []
    except httpx.HTTPError as exc:
        return False, f"連線失敗：{exc}", []
