# core/api_client.py
# 統一 API 客戶端
# 處理：串流接收、think 過濾、截斷與重複輸出偵測、重試退避、JSON 搶救

import re
import json
import math
import time
from typing import Any, Callable

import core.logger as log
import core.usage as usage
from core.config import get, max_tokens_for
from core.errors import StepError
from core.language import count_mixed
from core.http_client import ApiError, ChatClient, check_abort
from core.prompts import build_repair_messages


# ============================================================
#  Think 內容清理
# ============================================================

def _strip_think_tags(text: str) -> str:
    """移除 <think>...</think> 標籤及其內容（DeepSeek / Qwen 等）"""
    if not text:
        return ""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()


# ============================================================
#  JSON 搶救
# ============================================================

def _strip_code_fence(text: str) -> str:
    text = re.sub(r"^```(?:json)?\s*", "", text.strip())
    return re.sub(r"\s*```$", "", text)


def _rescue_json_scan(raw: str, accept: Callable[[Any], bool]) -> Any:
    """
    第一層搶救：從每個 { 或 [ 開始嘗試解析，回傳第一個通過 accept 的結果。
    處理模型在 JSON 前後多輸出說明文字的情況。

    必須用 accept 把關：外層 JSON 損壞時，內層的 tags、aliases 等小陣列
    仍是合法 JSON，不能把它們當成完整結果。
    """
    decoder = json.JSONDecoder(strict=False)
    for match in re.finditer(r"[{\[]", raw):
        try:
            value, _ = decoder.raw_decode(raw, match.start())
        except json.JSONDecodeError:
            continue
        if accept(value):
            return value
    return None


def _rescue_json_model(raw: str, client: ChatClient, model: str) -> Any:
    """第二層搶救：讓高性能模型重新格式化損壞的 JSON。"""
    log.warning("JSON 掃描搶救失敗，嘗試呼叫模型修復...")

    repaired = call_api(
        client=client,
        model=model,
        messages=build_repair_messages(raw),
        temperature=0.0,
        max_tokens=max_tokens_for("analyze"),
        thinking_mode=get("analyze_thinking_mode", "auto"),
    )
    if repaired is None:
        return None
    try:
        return json.loads(_strip_code_fence(repaired), strict=False)
    except json.JSONDecodeError as e:
        log.error(f"模型 JSON 修復失敗：{e}")
        return None


def parse_json_response(
    raw: str,
    client: ChatClient,
    pro_model: str,
    accept: Callable[[Any], bool],
) -> Any:
    """
    嘗試解析 JSON，失敗時依序嘗試：
    1. 直接解析
    2. 從文字中掃描出符合 accept 的 JSON
    3. 模型修復（使用高性能模型）
    回傳解析結果，全部失敗時回傳 None。
    """
    if not raw:
        return None

    cleaned = _strip_code_fence(raw)

    try:
        return json.loads(cleaned, strict=False)
    except json.JSONDecodeError:
        pass

    log.warning("直接解析失敗，嘗試從文字中掃描 JSON...")

    rescued = _rescue_json_scan(cleaned, accept)
    if rescued is not None:
        log.success("JSON 掃描搶救成功")
        return rescued

    rescued = _rescue_json_model(cleaned, client, pro_model)
    if rescued is not None:
        log.success("模型修復成功")
        return rescued

    log.error("所有 JSON 搶救方式均失敗")
    return None


# ============================================================
#  API 客戶端工廠
# ============================================================

def make_client(api_key: str, api_base: str) -> ChatClient:
    """建立 OpenAI 相容客戶端"""
    return ChatClient(api_key, api_base)


def make_extract_client() -> ChatClient:
    """建立資料擷取用客戶端（性價比模型）"""
    return make_client(
        api_key=get("api_key"),
        api_base=get("api_base", "https://api.openai.com/v1"),
    )


def make_analyze_client() -> ChatClient:
    """建立資料分析用客戶端（高性能模型）"""
    return make_client(
        api_key=get("pro_api_key"),
        api_base=get("pro_api_base", "https://api.openai.com/v1"),
    )


# ============================================================
#  統一 API 呼叫（含重試、退避、think 處理）
# ============================================================

# 重複輸出偵測：結尾這麼長的文字若完全由短片段循環組成，視為模型失控
_LOOP_WINDOW     = 2000
_LOOP_MAX_PERIOD = 400
_LOOP_CHECK_STEP = 1000

# 這些錯誤重試也不會成功（請求格式、金鑰、權限、模型名稱）
_FATAL_STATUS = {400, 401, 402, 403, 404, 422}

# 這些錯誤和內容無關，換下一段也一樣會失敗，必須中止整個步驟：
# 金鑰錯誤、餘額不足、網址或模型名稱錯誤。
# 400、403 不能一概而論，可能只是這一段太長或被內容審查擋下，需要看訊息判斷
_SETUP_STATUS = {401, 402, 404}
_SETUP_HINTS  = ("insufficient_quota", "insufficient balance", "model not exist", "api key")


def _is_setup_error(e: Exception) -> bool:
    if not isinstance(e, ApiError):
        return False
    if e.fatal or e.status in _SETUP_STATUS:
        return True
    body = e.body.lower()
    return e.status in (400, 403, 429) and any(hint in body for hint in _SETUP_HINTS)

# 可有可無的參數：API 不接受時拿掉重送，並記住 (模型, 參數) 之後不再嘗試
_OPTIONAL_PARAMS = ("temperature", "stream_options", "thinking")
_unsupported: set[tuple[str, str]] = set()


# 遇到限流時，所有執行緒都等到這個時間點之後才繼續送出請求
_cooldown_until = 0.0


def _pause(seconds: float):
    """等待指定秒數，期間可以被中斷。"""
    for _ in range(math.ceil(seconds)):
        check_abort()
        time.sleep(1)


class _OutputRejected(Exception):
    """輸出已收到但不可用，且原樣重試沒有意義。"""


def _is_looping(text: str) -> bool:
    """判斷文字結尾是否陷入循環輸出。"""
    if len(text) < _LOOP_WINDOW:
        return False
    tail = text[-_LOOP_WINDOW:]
    return any(tail[p:] == tail[:-p] for p in range(1, _LOOP_MAX_PERIOD + 1))


class _LoopGuard:
    """累積串流文字，每隔一段長度檢查一次是否循環。"""

    def __init__(self):
        self.parts: list[str] = []
        self._tail = ""
        self._unchecked = 0

    def add(self, piece: str):
        self.parts.append(piece)
        self._tail = (self._tail + piece)[-_LOOP_WINDOW:]
        self._unchecked += len(piece)
        if self._unchecked >= _LOOP_CHECK_STEP:
            self._unchecked = 0
            if _is_looping(self._tail):
                raise ValueError("模型陷入重複輸出，已提前中止")


def _stream_once(client: ChatClient, params: dict, timeout: float) -> str:
    """
    發出一次串流請求，回傳完整的 content。

    使用串流是因為輸出可能很長：逾時只計算「多久沒收到新資料」，
    而且發現重複輸出時可以立刻中斷，不必等到輸出上限。
    """
    content, reasoning = _LoopGuard(), _LoopGuard()
    finish_reason = None
    reported = None
    started = False

    stream = client.stream(params, timeout)
    try:
        for event in stream:
            started = True
            reported = event.get("usage") or reported
            if not event.get("choices"):
                continue
            choice = event["choices"][0]
            delta = choice.get("delta") or {}
            # DeepSeek 等模型把思考過程放在獨立欄位，不屬於回答
            if delta.get("reasoning_content"):
                reasoning.add(delta["reasoning_content"])
            if delta.get("content"):
                content.add(delta["content"])
            finish_reason = choice.get("finish_reason") or finish_reason
    finally:
        stream.close()
        if started:  # 中途中斷的請求同樣會被計費，也要記錄
            usage.record(params["model"], reported)

    if finish_reason == "length":
        limit = params.get("max_tokens")
        raise _OutputRejected(
            "輸出達到長度上限而被截斷，結果不完整，已捨棄\n"
            f"  → 目前上限：{limit or '未指定（由 API 決定）'}\n"
            "  → 請在 config.yaml 調高 extract_max_tokens / analyze_max_tokens，"
            "調低 max_chunk_chars，或把 extract_mode 改為 separate"
        )
    if finish_reason == "content_filter":
        received = "".join(content.parts)
        if received:
            where = f"已輸出 {len(received)} 字，斷在：…{received[-100:]}"
        elif reasoning.parts:
            where = "還在思考階段，尚未開始回答"
        else:
            where = "一個字都還沒輸出"
        raise _OutputRejected(
            f"輸出被 API 的內容審查攔截\n  → {where}\n"
            "  → 可以試試把 config.yaml 的 prompt_layout 改為 hint_first 或 classic"
        )

    return "".join(content.parts)


def call_api(
    client: ChatClient,
    model: str,
    messages: list[dict],
    *,
    temperature: float = 0.4,
    max_tokens: int | None = None,       # None = 不指定，使用模型上限
    timeout: int = 600,                  # 多久沒收到新資料算逾時（秒）
    thinking_mode: str | bool = "auto",  # "auto" = 由模型決定 | False = 要求不要思考
    source: str = "",                    # 原始資料，用來檢查輸出有沒有混用繁簡
) -> str | None:
    """
    統一 API 呼叫入口。

    - 自動處理重試（指數退避）
    - 自動過濾 think 內容
    - 輸出被截斷或為空時視為失敗，不會把殘缺結果交給後續步驟

    回傳純文字內容，失敗時回傳 None。
    設定或帳戶有問題（重試或換一段都沒用）時拋出 StepError。
    """
    retry_limit = max(1, int(get("retry_limit", 3)))
    params = dict(
        model=model, messages=messages,
        temperature=temperature,
        stream_options={"include_usage": True},  # 回報 token 用量與快取命中
    )
    if thinking_mode in (False, "false"):
        # DeepSeek 等模型預設會先思考再回答，思考的 token 也照輸出計費
        params["thinking"] = {"type": "disabled"}
    for name in _OPTIONAL_PARAMS:
        if name in params and (model, name) in _unsupported:
            del params[name]
    if max_tokens:
        params["max_tokens"] = max_tokens

    global _cooldown_until
    attempt = 1
    mixed: str | None = None  # 混用繁簡的第一次輸出
    while True:
        _pause(_cooldown_until - time.monotonic())
        check_abort()
        try:
            content = _strip_think_tags(_stream_once(client, params, timeout))
            if not content:
                raise ValueError("API 回傳空內容")
            if mixed is not None:  # 已重試過一次，選混用較少的
                return min(mixed, content, key=lambda c: count_mixed(c, source))
            # 長篇輸出裡零星幾個字不值得重送整個請求
            if count_mixed(content, source) > len(content) / 1000:
                log.info("輸出混用繁體與簡體，重試一次")
                mixed = content
                continue
            return content

        except _OutputRejected as e:
            log.error(f"API 輸出不可用：{e}")
            return mixed

        except Exception as e:
            check_abort()  # 連線是被我們自己切斷的，不是 API 的問題
            err_str = str(e)
            status = e.status if isinstance(e, ApiError) else None

            # 例如 Claude 4.7 以後的模型不接受 temperature，拿掉後立即重送
            rejected = None
            if status in (400, 422):
                rejected = next(
                    (n for n in _OPTIONAL_PARAMS if n in params and n in e.body), None
                )
            if rejected:
                log.info(f"{model} 不接受 {rejected} 參數，已略過")
                _unsupported.add((model, rejected))
                del params[rejected]
                continue

            if _is_setup_error(e):
                raise StepError(
                    f"API 設定或帳戶有問題，已停止：{err_str}\n"
                    f"  → 模型：{model}\n"
                    "  → 請檢查 config.yaml 的 api_key、api_base、model，以及帳戶餘額\n"
                    "  → 已完成的部分會保留，修正後重跑即可接續"
                ) from None
            if status in _FATAL_STATUS:
                log.error(f"API 拒絕請求：{err_str}")
                return mixed
            if attempt >= retry_limit:
                log.error(f"API 呼叫失敗（第 {attempt} 次，已達上限）：{err_str}")
                return mixed

            is_rate_limit = (
                status == 429 or "429" in err_str or "rate limit" in err_str.lower()
            )
            wait = (4 ** attempt) if is_rate_limit else (2 * attempt)
            log.warning(
                f"API 呼叫失敗（第 {attempt}/{retry_limit} 次）：{err_str}\n"
                f"  → {'限流，' if is_rate_limit else ''}等待 {wait} 秒後重試"
            )
            if is_rate_limit:
                _cooldown_until = max(_cooldown_until, time.monotonic() + wait)
            else:
                _pause(wait)
            attempt += 1
