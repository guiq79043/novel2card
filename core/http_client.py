# core/http_client.py
# OpenAI 相容的串流聊天客戶端，只使用 Python 標準庫。
#
# 不使用 openai 套件：它依賴的 jiter、pydantic-core 含有 Rust 程式碼，
# 在 Termux 上沒有現成的安裝檔，必須現場編譯。請勿改回需要編譯的套件。

import http.client
import json
import socket
import ssl
import threading
import urllib.error
import urllib.request
import weakref
from typing import Iterator

_CONNECT_TIMEOUT = 30       # 建立連線的上限（秒）；等待回應的時間由呼叫端決定
_ERROR_BODY_LIMIT = 100_000


class ApiError(Exception):
    """API 回傳錯誤，或回應無法使用。"""

    def __init__(self, message: str, status: int | None = None,
                 body: str = "", fatal: bool = False):
        super().__init__(message)
        self.status = status
        self.body   = body      # 完整的錯誤內容，用來判斷是哪個參數有問題
        self.fatal  = fatal     # 重試也不會成功


# ============================================================
#  連線
# ============================================================

_aborting = threading.Event()
_sockets: "weakref.WeakSet[socket.socket]" = weakref.WeakSet()
_sockets_lock = threading.Lock()


class Aborted(BaseException):
    """
    使用者中斷，或其他執行緒發生嚴重錯誤。
    繼承 BaseException，才不會被當成一般錯誤而重試或標記為失敗。
    """


def abort_all():
    """切斷所有進行中的連線，讓等待回應的執行緒立刻結束。"""
    _aborting.set()
    with _sockets_lock:
        for sock in list(_sockets):
            try:
                # 直接呼叫底層的 shutdown；SSLSocket 的版本會改動其他執行緒正在使用的狀態
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass  # 已經關閉


def reset_abort():
    _aborting.clear()


def check_abort():
    if _aborting.is_set():
        raise Aborted()


class _QuickConnect:
    """連線階段使用較短的逾時，連上之後才換成呼叫端指定的逾時。"""

    def connect(self):
        read_timeout, self.timeout = self.timeout, _CONNECT_TIMEOUT
        try:
            super().connect()
        finally:
            self.timeout = read_timeout
        self.sock.settimeout(read_timeout)
        with _sockets_lock:
            _sockets.add(self.sock)
        check_abort()  # 連線期間才被中斷的，這裡攔下


class _HTTPConnection(_QuickConnect, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_QuickConnect, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, context):
        super().__init__(context=context)
        self._ssl_context = context

    def https_open(self, req):
        return self.do_open(_HTTPSConnection, req, context=self._ssl_context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟隨轉址，否則 API key 會被一起送到另一個網站。"""

    def redirect_request(self, *args, **kwargs):
        return None


def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    try:
        import certifi  # 不是必要套件；系統沒有根憑證而剛好裝了它時可以派上用場
        context.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        pass
    return context


# ============================================================
#  客戶端
# ============================================================

class ChatClient:
    def __init__(self, api_key: str, api_base: str):
        self._key = str(api_key or "").strip()
        base = str(api_base or "").strip().rstrip("/")
        self._url = base if base.endswith("/chat/completions") else base + "/chat/completions"
        self._opener = None

    def stream(self, payload: dict, timeout: float) -> Iterator[dict]:
        """
        送出請求，逐一產生串流事件（已解析的 dict）。
        timeout 是「多久沒收到新資料」的上限。
        提前停止時請呼叫產生器的 close()，連線會立即關閉。
        """
        response = self._open({**payload, "stream": True}, timeout)
        with response:
            content_type = response.headers.get_content_type()
            if content_type == "text/event-stream":
                yield from _read_events(response)
            else:
                yield _read_whole(response, content_type)

    def _open(self, payload: dict, timeout: float):
        if not self._url.startswith(("http://", "https://")):
            raise ApiError("api_base 必須以 http:// 或 https:// 開頭", fatal=True)
        if not (self._key.isascii() and self._key.isprintable()):
            raise ApiError("api_key 含有中文或特殊字元，請重新複製", fatal=True)
        if self._opener is None:
            self._opener = urllib.request.build_opener(
                _HTTPHandler, _HTTPSHandler(_ssl_context()), _NoRedirect,
            )
        request = urllib.request.Request(
            self._url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8", "replace"),
            headers={
                "Content-Type":  "application/json",
                "Accept":        "text/event-stream",
                "Authorization": f"Bearer {self._key}",
                "User-Agent":    "novel2card",  # 預設的 Python-urllib 常被防火牆封鎖
            },
            method="POST",
        )
        try:
            return self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as e:
            raise _http_error(e) from None
        except urllib.error.URLError as e:
            raise _connection_error(e.reason) from None


# ============================================================
#  回應解析
# ============================================================

def _read_events(response) -> Iterator[dict]:
    """解析 SSE。連線在結束標記之前中斷時拋出錯誤，避免把殘缺內容當成完整回答。"""
    finished = False
    data: list[str] = []
    for raw in response:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].strip())
            continue
        if line or not data:  # 註解（如 DeepSeek 排隊時的 keep-alive）、event 等其他欄位
            continue
        event, data = _parse_event("\n".join(data)), []
        if event is None:
            return
        finished = finished or _has_finish_reason(event)
        yield event

    if data:  # 最後一個事件後面沒有空行
        event = _parse_event("\n".join(data))
        if event is None:
            return
        finished = finished or _has_finish_reason(event)
        yield event
    if not finished:
        raise ApiError("連線在回答完成前中斷")


def _parse_event(text: str) -> dict | None:
    """回傳事件內容；結束標記回傳 None。"""
    if text == "[DONE]":
        return None
    try:
        event = json.loads(text)
    except json.JSONDecodeError:
        raise ApiError(f"無法解析串流內容：{text[:200]}") from None
    if not isinstance(event, dict):
        raise ApiError(f"無法解析串流內容：{text[:200]}")
    if event.get("error"):
        raise ApiError(f"API 在串流途中回報錯誤：{_error_message(event, text)}", body=text)
    return event


def _has_finish_reason(event: dict) -> bool:
    return any(c.get("finish_reason") for c in event.get("choices") or [])


def _read_whole(response, content_type: str) -> dict:
    """有些 API 不支援串流，會一次回傳完整的 JSON。轉成和串流事件相同的格式。"""
    text = response.read().decode("utf-8", "replace")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        raise ApiError(
            f"回應不是 API 的格式（{content_type}），請檢查 api_base 是否正確，"
            "例如結尾是否少了 /v1", fatal=True,
        )
    if data.get("error") or not data.get("choices"):
        raise ApiError(f"API 回報錯誤：{_error_message(data, text)}", body=text)
    for choice in data["choices"]:
        choice["delta"] = choice.get("message")
    return data


# ============================================================
#  錯誤訊息
# ============================================================

def _error_message(data, text: str) -> str:
    """各家的錯誤格式不同，取不到訊息時顯示原始內容。"""
    if isinstance(data, list) and data:  # Gemini 會把錯誤包在陣列裡
        data = data[0]
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict) and error.get("message"):
        return str(error["message"])
    if isinstance(error, str) and error:
        return error
    return text[:500]


def _http_error(e: urllib.error.HTTPError) -> ApiError:
    with e:
        try:
            body = e.read(_ERROR_BODY_LIMIT).decode("utf-8", "replace")
        except (OSError, http.client.HTTPException):
            body = ""
    if 300 <= e.code < 400:
        return ApiError(
            f"api_base 被轉址到 {e.headers.get('Location')}，請確認並直接填入正確的網址",
            e.code, body, fatal=True,
        )
    try:
        message = _error_message(json.loads(body), body)
    except json.JSONDecodeError:
        is_page = body.lstrip()[:1] == "<"
        message = "伺服器回傳的是網頁，若持續發生請檢查 api_base" if is_page else body[:500]
    return ApiError(f"HTTP {e.code}：{message or e.reason}", e.code, body)


def _connection_error(reason) -> ApiError:
    if isinstance(reason, ssl.SSLCertVerificationError):
        return ApiError(
            f"無法驗證網站憑證：{reason.verify_message}\n"
            "  → 請確認裝置的日期時間正確；Termux 可執行 pkg install ca-certificates",
            fatal=True,
        )
    if isinstance(reason, socket.gaierror):
        return ApiError(f"找不到主機，請檢查網路和 api_base：{reason}")
    return ApiError(f"連線失敗：{reason}")
