# core/extraction.py
# 擷取流程（02a、02b、合併擷取共用）
#
# 每個 chunk 只詢問「還沒完成」的部分：
#   兩者都要且都沒完成 → 一次請求同時擷取
#   只剩其中一項       → 只問那一項
# 角色與世界書各有獨立的輸出與進度，因此合併與分開擷取可以隨時切換、互相接續。
#
# 選用的額外擷取，各自多一次請求、各有獨立進度，可以事後再開啟：
#   focus_characters → 只仔細整理主角
#   track_changes    → 只整理角色的變化（心態、關係、身體、催眠等）
#   track_motives    → 只整理角色這樣做的原因
# 必須緊接在同一個 chunk 之後送出：小說部分完全相同，API 的前綴快取才來得及命中。

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import core.logger as log
import core.parallel as parallel
import core.usage as usage
from core.api_client import (
    make_extract_client, make_analyze_client,
    call_api, parse_json_response,
)
from core.config import (
    focus_groups, get, load_config, max_tokens_for, require_settings,
)
from core.errors import StepError
from core.file_utils import (
    chunk_number, read_json, read_text, write_text, write_json,
    list_files, ensure_dirs, text_fingerprint,
)
from core.progress import ProgressTracker
from core.prompts import (
    CHARACTER_FIELDS, CHARACTER_LIST_FIELDS, EXTRACT_PLACEHOLDERS, MOTIVE_BASES,
    build_changes_messages, build_extract_messages, build_focus_messages,
    build_motives_messages,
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
            if field in CHARACTER_LIST_FIELDS:
                cleaned[field] = _string_list(value)
            elif isinstance(value, list):
                cleaned[field] = "\n".join(_string_list(value))
            else:
                cleaned[field] = _text(value)
        valid.append(cleaned)
    return valid


def _clean_changes(items: list) -> list[dict]:
    valid = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name, changes = _text(item.get("name")), _string_list(item.get("changes"))
        if name and changes:
            valid.append({"name": name, "changes": changes})
    return valid


def _clean_motives(items: list) -> list[dict]:
    """整理成「做了什麼 → 為什麼（依據）」一句話，後續步驟不必處理巢狀結構。"""
    valid = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("motives"), list):
            continue
        name, motives = _text(item.get("name")), []
        for motive in item["motives"]:
            if not isinstance(motive, dict):
                continue
            action, reason = _text(motive.get("action")), _text(motive.get("reason"))
            if not action:
                continue
            basis = _text(motive.get("basis"))
            if not reason:
                basis = "未說明"
            elif basis not in MOTIVE_BASES:
                basis = "從行動推測"  # 沒有照規定填，當成最不確定的一種
            motives.append(f"{action} → {'沒有說明' if basis == '未說明' else f'{reason}（{basis}）'}")
        if name and motives:
            valid.append({"name": name, "motives": motives})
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
_FOCUS   = _Target("主角", "focus", "focus", _clean_characters)
_CHANGES = _Target("變化", "changes", "changes", _clean_changes)
_MOTIVES = _Target("動機", "motives", "motives", _clean_motives)


# ============================================================
#  單一 chunk
# ============================================================

def _acceptor(needed: tuple[str, ...]) -> Callable:
    """JSON 搶救用：判斷解析出的片段是不是完整的擷取結果。"""
    def accept(data) -> bool:
        return isinstance(data, dict) and all(key in data for key in needed)
    return accept


def _request(messages: list[dict], needed: tuple[str, ...], raw_dirs: list[Path],
             clients, chunk_name: str, text: str) -> dict[str, list]:
    """
    送出一次擷取請求，回傳 {欄位: 尚未清理的 list}。
    失敗的欄位不會出現在結果中；其餘欄位仍可保存，重跑時只補問缺少的。
    """
    extract_client, analyze_client = clients
    raw = call_api(
        client=extract_client,
        model=get("model"),
        messages=messages,
        temperature=0.3,
        max_tokens=max_tokens_for("extract"),
        thinking_mode=get("extract_thinking_mode", "auto"),
        source=text,
    )
    if raw is None:
        return {}

    for raw_dir in raw_dirs:
        write_text(raw_dir / f"{chunk_name}.txt", raw)

    data = parse_json_response(raw, analyze_client, get("pro_model"), _acceptor(needed))

    # 只問一項時，模型偶爾會省略外層直接回傳陣列
    if isinstance(data, list) and len(needed) == 1:
        data = {needed[0]: data}
    if not isinstance(data, dict):
        return {}

    return {key: data[key] for key in needed if isinstance(data.get(key), list)}


def _save_result(target: _Target, tracker: ProgressTracker, chunk_name: str,
                 fingerprint: str, text: str, key: str, items: list | None) -> bool:
    """保存一個目標的結果並更新進度。items 為 None 代表擷取失敗。"""
    bad_file = target.bad_dir / f"{chunk_name}.txt"
    if items is None:
        write_text(bad_file, text)
        tracker.mark_failed(chunk_name, "擷取失敗，詳見日誌")
        log.error(f"{chunk_name}：{target.label}資料擷取失敗")
        return False
    write_json(
        target.response_dir / f"{chunk_name}.json",
        {"chunk": chunk_name, key: items},
    )
    tracker.mark_success(chunk_name, fingerprint)
    bad_file.unlink(missing_ok=True)
    log.success(f"{chunk_name}：擷取 {len(items)} 筆{target.label}資料")
    return True


# ============================================================
#  額外擷取：主角重點、角色變化
# ============================================================

def _present_groups(groups: list[list[str]], text: str, chunk_name: str) -> list[list[str]]:
    """找出在這個 chunk 出場的主角：原文出現其名稱，或第一次擷取已認出此人。"""
    found: set[str] = set()
    result_file = _TARGETS["characters"].response_dir / f"{chunk_name}.json"
    if result_file.exists():
        for char in read_json(result_file).get("characters", []):
            found.update([char["name"], *char.get("aliases", [])])
    return [g for g in groups if any(n in text or n in found for n in g)]


def _extract_extra(target: _Target, messages: list[dict], groups: list[list[str]],
                   clients, chunk_name: str, text: str) -> list | None:
    """
    送出一次額外擷取。有指定角色時，name 統一成主名，並捨棄多寫的其他角色。
    失敗時回傳 None。
    """
    data = _request(messages, ("characters",), [target.raw_dir], clients, chunk_name, text)
    if "characters" not in data:
        return None

    items = target.clean(data["characters"])
    if not groups:
        return items
    main_name = {name: g[0] for g in groups for name in g}
    return [
        {**item, "name": main_name[item["name"]]}
        for item in items if item["name"] in main_name
    ]


# ============================================================
#  主流程
# ============================================================

@usage.step("資料擷取")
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

    groups = focus_groups() if "characters" in keys else []
    targets = {key: _TARGETS[key] for key in keys}
    prints  = {key: fingerprints for key in keys}
    # 額外擷取：{鍵: (目標, 統計名稱, 建立訊息的函式)}
    extras = {}
    if groups:
        extras["focus"] = (_FOCUS, "主角重點擷取", build_focus_messages)
    if get("track_changes", False) and "characters" in keys:
        extras["changes"] = (_CHANGES, "狀態變化擷取", build_changes_messages)
    if get("track_motives", False) and "characters" in keys:
        extras["motives"] = (_MOTIVES, "動機擷取", build_motives_messages)

    # 主角名單改變時，額外擷取需要重做
    signature = json.dumps(groups, ensure_ascii=False)
    for key, (target, _, _) in extras.items():
        targets[key] = target
        prints[key]  = {
            name: text_fingerprint(text + signature) for name, text in chunks.items()
        }

    trackers: dict[str, ProgressTracker] = {}
    pending: dict[str, set[str]] = {}
    for key, target in targets.items():
        ensure_dirs(target.response_dir, target.raw_dir, target.bad_dir)
        trackers[key] = ProgressTracker(target.progress_file)
        trackers[key].clean_stale(set(chunks))
        pending[key] = set(trackers[key].pending_chunks(prints[key]))

        # 移除已不存在或內容已變的舊結果，避免混進後續步驟
        for old in list_files(target.response_dir, "*.json"):
            if old.stem in pending[key] or old.stem not in chunks:
                old.unlink()

    todo = [name for name in chunks if any(name in p for p in pending.values())]
    test_chunks = int(get("test_chunks", 0) or 0)
    if test_chunks > 0:
        # 只縮小這次要處理的範圍，其他段落的進度和結果都不動
        todo = [name for name in todo if chunk_number(name) <= test_chunks]
        log.info(f"試跑：只處理前 {test_chunks} 段")
    labels = "＋".join(t.label for t in targets.values())
    log.section(
        f"{labels}資料擷取開始\n"
        f"  總計：{len(chunks)} 個 chunk\n"
        f"  跳過：{len(chunks) - len(todo)} 個\n"
        f"  待處理：{len(todo)} 個"
    )
    if not todo:
        log.success("所有 chunk 已處理完畢，無需重跑")
        return

    clients = make_extract_client(), make_analyze_client()
    sleep_interval = float(get("api_sleep_interval", 2))
    failed: set[str] = set()

    def process(chunk_name: str):
        text   = chunks[chunk_name]
        needed = tuple(key for key in keys if chunk_name in pending[key])

        def save(key: str, field: str, items: list | None):
            if not _save_result(targets[key], trackers[key], chunk_name,
                                prints[key][chunk_name], text, field, items):
                failed.add(chunk_name)

        if needed:
            data = _request(
                build_extract_messages(needed, text), needed,
                [targets[key].raw_dir for key in needed], clients, chunk_name, text,
            )
            for key in needed:
                save(key, key, targets[key].clean(data[key]) if key in data else None)
            time.sleep(sleep_interval)

        for key, (target, step_name, build_messages) in extras.items():
            if chunk_name not in pending[key]:
                continue
            present = _present_groups(groups, text, chunk_name)
            if groups and not present:
                save(key, "characters", [])  # 主角沒有出場，不需要請求
                continue
            with usage.step(step_name):
                items = _extract_extra(
                    target, build_messages(present, text), present, clients, chunk_name, text
                )
            save(key, "characters", items)
            time.sleep(sleep_interval)

    parallel.run(todo, process, desc=f"擷取{labels}資料", unit="chunk")

    log.section(f"{labels}資料擷取完成")
    if failed:
        raise StepError(
            f"{len(failed)} 個 chunk 擷取失敗，結果不完整\n"
            "  → 失敗的原文保存在 data/bad_chunks/，原因請看上方訊息或日誌\n"
            "  → 重跑此步驟只會補處理失敗的部分"
        )
