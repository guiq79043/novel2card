# core/usage.py
# 消耗統計：依「步驟 × 模型」記錄請求數與 token 用量。
#
# 每次請求後立刻寫入 data/usage.json，中途中斷也不會遺失。
# 只計算 API 回報的數字，不自行估算；沒有回報的請求另外計數。

import contextvars
import threading
from contextlib import contextmanager
from pathlib import Path

import core.logger as log
from core.config import get
from core.file_utils import read_json, write_json

_FIELDS = ("requests", "unreported", "input", "cached", "output")

# 每個執行緒的工作各有自己的步驟名稱；None 代表不在任何步驟內
_step = contextvars.ContextVar("usage_step", default=None)
_lock = threading.Lock()
_run: dict = {}   # 本次執行的用量，結構與檔案相同：{步驟: {模型: {欄位: 數字}}}


# ============================================================
#  記錄
# ============================================================

@contextmanager
def step(name: str):
    """
    將區塊內的請求歸到指定步驟（也可以當裝飾器使用）。
    可以巢狀；最外層結束時輸出本次用量，失敗或中斷時也會輸出。
    """
    outermost = _step.get() is None
    if outermost:
        _run.clear()
    token = _step.set(name)
    try:
        yield
    finally:
        _step.reset(token)
        if outermost and _run:
            log.info("本次消耗：\n" + "\n".join(format_usage(_run)))


def record(model: str, usage: dict | None):
    """記錄一次請求。usage 為 API 回傳的用量 dict，None 代表沒有回報。"""
    counts = dict.fromkeys(_FIELDS, 0)
    counts["requests"] = 1
    if not usage:
        counts["unreported"] = 1
    else:
        counts["input"]  = usage.get("prompt_tokens") or 0
        counts["output"] = usage.get("completion_tokens") or 0
        counts["cached"] = _cached_tokens(usage)

    step_name = _step.get() or "其他"
    with _lock:
        total = load()
        for data in (_run, total):
            row = data.setdefault(step_name, {}).setdefault(model, dict.fromkeys(_FIELDS, 0))
            for field, value in counts.items():
                row[field] = row.get(field, 0) + value
        try:
            write_json(_usage_file(), total)
        except OSError as e:
            log.warning(f"消耗統計寫入失敗：{e}")


def _cached_tokens(usage: dict) -> int:
    """快取命中數的欄位各家不同：DeepSeek 有專屬欄位，其餘多沿用 OpenAI 格式。"""
    cached = usage.get("prompt_cache_hit_tokens")
    if cached is None:
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    return cached or 0


# ============================================================
#  讀取與顯示
# ============================================================

def _usage_file() -> Path:
    return Path(get("usage_file", "data/usage.json"))


def load() -> dict:
    """讀取目前這本小說的累計用量。"""
    try:
        data = read_json(_usage_file())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _cost(model: str, row: dict) -> float | None:
    """依 config 的 prices 計算費用；沒有填單價時回傳 None。"""
    prices = get("prices")
    price = prices.get(model) if isinstance(prices, dict) else None
    try:
        fresh, cached, output = (float(p) for p in price)
    except (TypeError, ValueError):
        return None
    return (
        (row["input"] - row["cached"]) * fresh
        + row["cached"] * cached
        + row["output"] * output
    ) / 1_000_000


def _format_row(row: dict, cost: float | None) -> str:
    rate = row["cached"] / row["input"] if row["input"] else 0
    text = (
        f"{row['requests']} 次請求｜輸入 {row['input']:,}（快取命中 {rate:.0%}）"
        f"｜輸出 {row['output']:,}"
    )
    if cost is not None:
        text += f"｜費用約 {cost:.4f}"
    if row["unreported"]:
        text += f"｜{row['unreported']} 次未回報用量"
    return text


def format_usage(data: dict) -> list[str]:
    """轉成可以直接顯示的文字行。單位為 token。"""
    lines = []
    total = dict.fromkeys(_FIELDS, 0)
    costs = []
    for step_name, models in data.items():
        lines.append(f"  {step_name}")
        for model, row in models.items():
            cost = _cost(model, row)
            costs.append(cost)
            lines.append(f"    {model}：{_format_row(row, cost)}")
            for field in _FIELDS:
                total[field] += row[field]
    if len(costs) > 1:
        # 有模型沒填單價時，不顯示會誤導人的部分總額
        total_cost = None if None in costs else sum(costs)
        lines.append(f"  合計：{_format_row(total, total_cost)}")
    return lines
