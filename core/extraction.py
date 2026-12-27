# core/extraction.py
# 擷取流程（02a、02b、合併擷取共用）
#
# 每個 chunk 只詢問「還沒完成」的部分：
#   兩者都要且都沒完成 → 一次請求同時擷取
#   只剩其中一項       → 只問那一項
# 角色與世界書各有獨立的輸出與進度，因此合併與分開擷取可以隨時切換、互相接續。

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import core.logger as log
from core.api_client import (
    make_extract_client, make_analyze_client,
    call_api, parse_json_response,
)
from core.config import get, load_config, max_tokens_for, require_settings
from core.errors import StepError
from core.file_utils import (
    read_text, write_text, write_json,
    list_files, ensure_dirs, text_fingerprint,
)
from core.progress import ProgressTracker
from core.prompts import (
    CHARACTER_FIELDS, EXTRACT_PLACEHOLDERS, build_extract_messages,
)


# ============================================================
#  資料驗證
# ============================================================

def _text(value) -> str:
    """轉成乾淨的字串；null 或照抄範例的說明文字視為沒有內容。"""
    text = str(value or "").strip()
    return "" if text in EXTRACT_PLACEHOLDERS else text


def _string_list(value) -> list[str]:
    """模型可能把陣列欄位填成字串或 null，統一成字串陣列。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [text for v in value if (text := _text(v))]


def _clean_characters(items: list) -> list[dict]:
    valid = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"))
        if not name:
            continue
        cleaned = {"name": name, "aliases": _string_list(item.get("aliases"))}
        for field in CHARACTER_FIELDS:
            value = item.get(field)
            if field == "quotes":
                cleaned[field] = _string_list(value)
            elif isinstance(value, list):
                cleaned[field] = "\n".join(_string_list(value))
            else:
                cleaned[field] = _text(value)
        valid.append(cleaned)
    return valid


_WORLD_TYPES = {"location", "event", "faction", "rule", "item", "other"}


def _clean_world_entries(items: list) -> list[dict]:
    valid = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name    = _text(item.get("name"))
        content = _text(item.get("content"))
        if not name or not content:
            continue
        entry_type = item.get("type")
        valid.append({
            "type":     entry_type if entry_type in _WORLD_TYPES else "other",
            "name":     name,
            "keywords": _string_list(item.get("keywords")),
            "content":  content,
        })
    return valid


# ============================================================
#  擷取目標
# ============================================================

@dataclass(frozen=True)
class _Target:
    label: str
    prefix: str          # 設定鍵前綴
    folder: str          # 預設資料夾名稱
    clean: Callable[[list], list[dict]]

    def directory(self, kind: str, base: str) -> Path:
        return Path(get(f"{self.prefix}_{kind}_dir", f"data/{base}/{self.folder}"))

    @property
    def response_dir(self) -> Path:
        return self.directory("response", "responses")

    @property
    def raw_dir(self) -> Path:
        return self.directory("raw", "raw_responses")

    @property
    def bad_dir(self) -> Path:
        return self.directory("bad", "bad_chunks")

    @property
    def progress_file(self) -> str:
        return get(f"{self.prefix}_progress_file", f"data/progress_{self.folder}.json")


_TARGETS = {
    "characters":    _Target("角色",   "char", "characters", _clean_characters),
    "world_entries": _Target("世界書", "wb",   "worldbook",  _clean_world_entries),
}


# ============================================================
#  單一 chunk
# ============================================================

def _acceptor(needed: tuple[str, ...]) -> Callable:
    """JSON 搶救用：判斷解析出的片段是不是完整的擷取結果。"""
    def accept(data) -> bool:
        return isinstance(data, dict) and all(key in data for key in needed)
    return accept


def _extract_chunk(text: str, needed: tuple[str, ...], clients, chunk_name: str) -> dict:
    """
    擷取一個 chunk，回傳 {目標: 清理後的 list}。
    失敗的目標不會出現在結果中；其餘目標仍可保存，重跑時只補問缺少的。
    """
    extract_client, analyze_client = clients
    raw = call_api(
        client=extract_client,
        model=get("model"),
        messages=build_extract_messages(needed, text),
        temperature=0.3,
        max_tokens=max_tokens_for("extract"),
        thinking_mode=get("extract_thinking_mode", "auto"),
    )
    if raw is None:
        return {}

    for key in needed:
        write_text(_TARGETS[key].raw_dir / f"{chunk_name}.txt", raw)

    data = parse_json_response(raw, analyze_client, get("pro_model"), _acceptor(needed))

    # 只問一項時，模型偶爾會省略外層直接回傳陣列
    if isinstance(data, list) and len(needed) == 1:
        data = {needed[0]: data}
    if not isinstance(data, dict):
        return {}

    return {
        key: _TARGETS[key].clean(data[key])
        for key in needed
        if isinstance(data.get(key), list)
    }


# ============================================================
#  主流程
# ============================================================

def run_extraction(*keys: str):
    """對所有 chunk 擷取指定目標（characters、world_entries 或兩者）。"""
    load_config()
    # pro 模型用於修復損壞的 JSON
    require_settings(
        "api_key", "api_base", "model",
        "pro_api_key", "pro_api_base", "pro_model",
    )

    chunk_dir = Path(get("chunk_output_dir", "data/chunks"))
    chunks = {f.stem: read_text(f) for f in list_files(chunk_dir, "*.txt")}
    if not chunks:
        raise StepError(f"在 {chunk_dir} 中找不到 chunk 檔案，請先執行步驟 01 分割小說")
    fingerprints = {name: text_fingerprint(text) for name, text in chunks.items()}

    trackers: dict[str, ProgressTracker] = {}
    pending: dict[str, set[str]] = {}
    for key in keys:
        target = _TARGETS[key]
        ensure_dirs(target.response_dir, target.raw_dir, target.bad_dir)
        trackers[key] = ProgressTracker(target.progress_file)
        trackers[key].clean_stale(set(chunks))
        pending[key] = set(trackers[key].pending_chunks(fingerprints))

        # 移除已不存在或內容已變的舊結果，避免混進後續步驟
        for old in list_files(target.response_dir, "*.json"):
            if old.stem in pending[key] or old.stem not in chunks:
                old.unlink()

    todo = [name for name in chunks if any(name in pending[key] for key in keys)]
    labels = "＋".join(_TARGETS[key].label for key in keys)
    log.section(
        f"{labels}資料擷取開始\n"
        f"  總計：{len(chunks)} 個 chunk\n"
        f"  已完成：{len(chunks) - len(todo)} 個（跳過）\n"
        f"  待處理：{len(todo)} 個"
    )
    if not todo:
        log.success("所有 chunk 已處理完畢，無需重跑")
        return

    clients = make_extract_client(), make_analyze_client()
    sleep_interval = float(get("api_sleep_interval", 2))
    failed: set[str] = set()

    for chunk_name in log.progress(todo, desc=f"擷取{labels}資料", unit="chunk"):
        text    = chunks[chunk_name]
        needed  = tuple(key for key in keys if chunk_name in pending[key])
        results = _extract_chunk(text, needed, clients, chunk_name)

        for key in needed:
            target   = _TARGETS[key]
            bad_file = target.bad_dir / f"{chunk_name}.txt"
            if key in results:
                write_json(
                    target.response_dir / f"{chunk_name}.json",
                    {"chunk": chunk_name, key: results[key]},
                )
                trackers[key].mark_success(chunk_name, fingerprints[chunk_name])
                bad_file.unlink(missing_ok=True)
                log.success(f"{chunk_name}：擷取 {len(results[key])} 筆{target.label}資料")
            else:
                write_text(bad_file, text)
                trackers[key].mark_failed(chunk_name, "擷取失敗，詳見日誌")
                failed.add(chunk_name)
                log.error(f"{chunk_name}：{target.label}資料擷取失敗")

        time.sleep(sleep_interval)

    log.section(f"{labels}資料擷取完成")
    if failed:
        raise StepError(
            f"{len(failed)} 個 chunk 擷取失敗，結果不完整\n"
            "  → 失敗的原文保存在 data/bad_chunks/，原因請看上方訊息或日誌\n"
            "  → 重跑此步驟只會補處理失敗的部分"
        )
