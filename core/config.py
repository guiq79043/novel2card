# core/config.py
# 統一設定載入模組
#
# config.yaml 含有 API key，不納入 git；
# 第一次執行時會自動從 config.example.yaml 複製一份。

import re
import shutil
import yaml
from pathlib import Path

from core.errors import StepError

EXAMPLE_NAME = "config.example.yaml"

_config_cache: dict | None = None
_config_path: str = "config.yaml"
_overrides: dict = {}   # 只對本次執行有效的設定（試跑、重做指定角色），不寫回檔案


def set_config_path(path: str):
    """允許在測試或特殊情境下指定不同的 config 路徑"""
    global _config_path, _config_cache
    _config_path = path
    _config_cache = None  # 清除快取，強制重新載入


def ensure_config_file() -> bool:
    """config.yaml 不存在時從範本建立。回傳 True 代表這次新建了檔案。"""
    path = Path(_config_path)
    if path.exists():
        return False
    example = path.parent / EXAMPLE_NAME
    if not example.exists():
        raise FileNotFoundError(
            f"找不到設定檔 {_config_path}，也找不到範本 {EXAMPLE_NAME}\n"
            "請確認是在專案目錄下執行。"
        )
    shutil.copyfile(example, path)
    return True


def load_config(force_reload: bool = False) -> dict:
    """
    載入並快取 config.yaml。
    同一次執行只讀取一次檔案，避免重複 I/O。
    force_reload=True 可強制重新讀取（用於測試）。
    """
    global _config_cache
    if _config_cache is None or force_reload:
        ensure_config_file()
        with open(_config_path, "r", encoding="utf-8-sig") as f:
            values = yaml.safe_load(f) or {}
        _config_cache = {**_unquote(values), **_overrides}
    return _config_cache


def _unquote(values: dict) -> dict:
    """
    還原被多加引號的設定，例如 track_changes: "false"、prices: "{}"。
    不處理的話，非空字串 "false" 會被當成開啟。
    以範本裡的型別為準，書名這類本來就是文字的設定不會被改動。
    """
    example = Path(_config_path).parent / EXAMPLE_NAME
    if not example.exists():
        return values
    with open(example, "r", encoding="utf-8-sig") as f:
        defaults = yaml.safe_load(f) or {}

    fixed = dict(values)
    for key, value in values.items():
        default = defaults.get(key)
        if not isinstance(value, str) or default is None or isinstance(default, str):
            continue
        try:
            parsed = yaml.safe_load(value)
        except yaml.YAMLError:
            continue
        is_number = type(default) in (int, float) and type(parsed) in (int, float)
        if is_number or type(parsed) is type(default):
            fixed[key] = parsed
    return fixed


def dump_config(values: dict) -> str:
    """轉成 config.yaml 的內容。文字一律加引號且不折行，和範本的寫法一致。"""
    lines = []
    for key, value in values.items():
        if isinstance(value, str):
            text = yaml.dump(value, default_style='"', allow_unicode=True, width=float("inf"))
            lines.append(f"{key}: {text}")
        else:
            lines.append(yaml.dump({key: value}, allow_unicode=True, sort_keys=False))
    return "".join(lines)


def set_overrides(values: dict):
    """暫時覆蓋 config.yaml 的設定，直到下次呼叫。"""
    global _overrides, _config_cache
    _overrides = dict(values)
    _config_cache = None


def get(key: str, default=None):
    """快捷取得單一設定值"""
    return load_config().get(key, default)


def is_unset(value) -> bool:
    """空值，或仍是範本裡的佔位文字（「填入你的…」「your_…_here」）"""
    text = str(value or "").strip()
    return (
        not text
        or text.startswith("填入")
        or (text.startswith("your_") and text.endswith("_here"))
    )


def require_settings(*keys: str):
    """確認必要設定都已填寫，否則中止步驟。"""
    missing = [k for k in keys if is_unset(get(k))]
    if missing:
        raise StepError(f"請先在 config.yaml 填寫：{'、'.join(missing)}")


def max_tokens_for(role: str) -> int | None:
    """
    取得輸出 token 上限。role 為 "extract" 或 "analyze"。
    回傳 None 代表請求中不帶 max_tokens，由 API 使用模型自己的上限。
    """
    value = int(get(f"{role}_max_tokens", 0) or 0)
    return value if value > 0 else None


def parse_focus(value) -> list[list[str]]:
    """
    解析 focus_characters，回傳 [[主名, 其他名稱...], ...]。

    接受 [["林夜", "夜哥"], ["蘇晴"]]、["林夜/夜哥", "蘇晴"] 或 "林夜/夜哥, 蘇晴"。
    同一個名稱只歸給最先出現的角色。
    """
    if isinstance(value, str):
        value = re.split(r"[,，、;；\n]", value)
    groups, used = [], set()
    for item in value or []:
        names = re.split(r"[/／]", item) if isinstance(item, str) else item
        if not isinstance(names, list):
            names = [names]
        group = []
        for name in (str(n or "").strip() for n in names):
            if name and name not in used:
                used.add(name)
                group.append(name)
        if group:
            groups.append(group)
    return groups


def focus_groups() -> list[list[str]]:
    return parse_focus(get("focus_characters"))
