# pipeline/05_create_worldbook.py
# 世界書生成模組
#
# 讀取 02b 擷取的原始世界書條目，
# 合併同名條目後使用高性能模型生成正式描述，
# 輸出符合 SillyTavern lorebook 格式的 JSON 檔案。
#
# 功能：
#   - 白名單篩選（只處理指定 type）
#   - 同名條目合併（直接拼接原始資料，保留語境差異）
#   - 同義條目合併（如「天京城」和「天京」，由模型判斷）
#   - 02b keywords 為基礎，模型補充修正
#   - 條目級斷點續傳（key = type_條目名稱）
#   - 按 type 分檔輸出（{novel_title}_地點.json 等）
#   - 自動優先級（rule > item > faction > location > event > other）
#
# 輸出：
#   data/worldbook/{novel_title}_規則.json
#   data/worldbook/{novel_title}_道具.json
#   data/worldbook/{novel_title}_勢力.json
#   data/worldbook/{novel_title}_地點.json
#   data/worldbook/{novel_title}_事件.json
#   data/worldbook/{novel_title}_其他.json
#   data/progress_worldbook_gen.json   ← 生成進度（獨立於擷取進度）

import json
import time
from collections import defaultdict
from pathlib import Path

from core.aliases import build_alias_map
from core.config import get, load_config, max_tokens_for, require_settings
from core.errors import StepError
from core.file_utils import (
    read_json, write_json, list_files, ensure_dirs,
    safe_filename, text_fingerprint,
)
from core.api_client import (
    make_analyze_client, call_api, parse_json_response,
)
from core.prompts import build_world_merge_messages, build_worldbook_messages
from core.progress import ProgressTracker
import core.logger as log
import core.parallel as parallel
import core.usage as usage


# ============================================================
#  常數定義
# ============================================================

# type → 中文分類名（用於檔名）
TYPE_ZH = {
    "rule":     "規則",
    "item":     "道具",
    "faction":  "勢力",
    "location": "地點",
    "event":    "事件",
    "other":    "其他",
}

# 預設優先級（config 可覆蓋）
# 對應 SillyTavern 的 order：數字越大越優先佔用世界書預算，也越靠近對話末端
DEFAULT_INSERTION_ORDER = {
    "rule":     100,
    "item":     90,
    "faction":  80,
    "location": 70,
    "event":    60,
    "other":    50,
}

# 斷點續傳的 key 格式
def _progress_key(entry_type: str, entry_name: str) -> str:
    return f"{entry_type}_{entry_name}"


# ============================================================
#  第一步：收集並合併原始條目
# ============================================================

def collect_raw_entries(wb_response_dir: Path) -> dict[str, dict]:
    """
    讀取所有 02b 輸出的 JSON，
    以 (type, name) 為 key 合併同名條目。

    回傳格式：
    {
      "location_天京城": {
        "type": "location",
        "name": "天京城",
        "keywords": ["天京", "京城", ...],   ← 所有來源的 keywords 聯集
        "raw_contents": ["來源1的描述", "來源2的描述", ...],
        "source_chunks": ["chunk_003", ...]
      },
      ...
    }
    """
    collected: dict[str, dict] = {}

    response_files = list_files(wb_response_dir, "*.json")
    if not response_files:
        return {}

    for rf in log.progress(response_files, desc="讀取世界書擷取結果", unit="個"):
        try:
            data = read_json(rf)
        except Exception as e:
            log.warning(f"讀取失敗，跳過：{rf.name} → {e}")
            continue

        if not isinstance(data, dict):
            continue

        chunk_name   = data.get("chunk", rf.stem)
        world_entries = data.get("world_entries", [])

        for entry in world_entries:
            if not isinstance(entry, dict):
                continue

            entry_type = entry.get("type", "other")
            entry_name = entry.get("name", "").strip()
            content    = entry.get("content", "").strip()
            keywords   = entry.get("keywords", [])

            if not entry_name or not content:
                continue

            pkey = _progress_key(entry_type, entry_name)

            if pkey not in collected:
                collected[pkey] = {
                    "type":         entry_type,
                    "name":         entry_name,
                    "keywords":     [],
                    "raw_contents": [],
                    "source_chunks": [],
                }

            # 直接拼接（保留語境差異，不做去重）
            collected[pkey]["raw_contents"].append(
                f"【來源：{chunk_name}】\n{content}"
            )
            collected[pkey]["source_chunks"].append(chunk_name)

            # keywords 取聯集（去重但保留順序）
            existing_kws = set(collected[pkey]["keywords"])
            for kw in (keywords if isinstance(keywords, list) else []):
                kw = kw.strip()
                if kw and kw not in existing_kws:
                    collected[pkey]["keywords"].append(kw)
                    existing_kws.add(kw)

    return collected


# ============================================================
#  第二步：白名單篩選
# ============================================================

def apply_whitelist(
    collected: dict[str, dict],
    whitelist: list[str],
) -> dict[str, dict]:
    """
    若 whitelist 非空，只保留指定 type 的條目。
    """
    if not whitelist:
        return collected

    filtered = {
        pkey: entry
        for pkey, entry in collected.items()
        if entry["type"] in whitelist
    }

    removed = len(collected) - len(filtered)
    if removed:
        log.info(
            f"白名單篩選：移除 {removed} 個條目\n"
            f"  保留 type：{whitelist}"
        )
    return filtered


# ============================================================
#  第三步：合併同義條目
# ============================================================

def merge_synonyms(collected: dict[str, dict], cache_path: Path) -> dict[str, dict]:
    """
    合併同一類型中名稱不同、但指向同一個東西的條目。

    判斷結果會存檔，重跑時只詢問新出現的名稱。除了省費用，
    也避免每次判斷略有出入，導致已生成的條目又被重做。
    """
    cache: dict[str, dict[str, str]] = {}
    if cache_path.exists():
        try:
            cache = read_json(cache_path)
        except (OSError, ValueError) as e:
            log.warning(f"合併紀錄讀取失敗，將重新判斷：{e}")

    by_type: dict[str, list[dict]] = defaultdict(list)
    for entry in collected.values():
        by_type[entry["type"]].append(entry)

    merged: dict[str, dict] = {}
    for entry_type, entries in by_type.items():
        entries = sorted(entries, key=lambda e: len(e["raw_contents"]), reverse=True)
        by_name = {e["name"]: e for e in entries}
        profiles = {
            name: {
                "name":     name,
                "keywords": e["keywords"][:5],
                "content":  e["raw_contents"][0].split("\n", 1)[-1][:80],
            }
            for name, e in by_name.items()
        }
        alias_map, failed = build_alias_map(
            list(by_name), profiles, build_world_merge_messages,
            known=cache.get(entry_type),
        )
        # 判斷失敗的不記錄，下次重跑時再試
        cache[entry_type] = {n: r for n, r in alias_map.items() if n not in failed}
        write_json(cache_path, cache)

        groups: dict[str, list[dict]] = defaultdict(list)
        for name, root in alias_map.items():
            groups[root].append(by_name[name])
        for root, members in groups.items():
            merged[_progress_key(entry_type, root)] = _join_entries(root, members)

    if len(merged) < len(collected):
        log.success(f"同義條目合併：{len(collected)} 個 → {len(merged)} 個")
    return merged


def _join_entries(name: str, members: list[dict]) -> dict:
    """將同義條目併成一筆，資料依章節順序排列。"""
    if len(members) == 1:
        return members[0]
    sources = sorted(
        (
            (chunk, content)
            for m in members
            for chunk, content in zip(m["source_chunks"], m["raw_contents"])
        ),
        key=lambda pair: (len(pair[0]), pair[0]),
    )
    synonyms = [m["name"] for m in members if m["name"] != name]
    keywords = [name, *synonyms, *(k for m in members for k in m["keywords"])]
    return {
        "type":          members[0]["type"],
        "name":          name,
        "synonyms":      synonyms,
        "keywords":      list(dict.fromkeys(keywords)),
        "raw_contents":  [content for _, content in sources],
        "source_chunks": [chunk for chunk, _ in sources],
    }


# ============================================================
#  第四步：生成單一條目
# ============================================================

def generate_entry(
    pkey: str,
    raw_entry: dict,
    client,
    pro_model: str,
    thinking_mode,
) -> dict | None:
    """
    使用高性能模型生成單一世界書條目。
    成功回傳解析後的 dict，失敗回傳 None。
    """
    raw_content = call_api(
        client=client,
        model=pro_model,
        messages=build_worldbook_messages(raw_entry),
        temperature=0.4,
        max_tokens=max_tokens_for("analyze"),
        thinking_mode=thinking_mode,
    )

    if raw_content is None:
        log.error(f"{pkey}：API 呼叫失敗")
        return None

    parsed = parse_json_response(
        raw_content, client, pro_model,
        accept=lambda d: isinstance(d, dict) and "content" in d,
    )
    if not isinstance(parsed, dict):
        log.error(f"{pkey}：JSON 解析失敗")
        return None

    # 基本驗證
    content = str(parsed.get("content") or "").strip()
    if not content:
        log.warning(f"{pkey}：content 為空，跳過")
        return None

    # 沒有關鍵字的條目在 SillyTavern 永遠不會觸發，依序退回原始關鍵字、條目名稱
    kws = parsed.get("keywords")
    kws = [str(k).strip() for k in kws if k] if isinstance(kws, list) else []
    if kws:  # 被合併掉的名稱也必須能觸發條目
        kws = list(dict.fromkeys([*kws, *raw_entry.get("synonyms", [])]))

    return {
        "name":     str(parsed.get("name") or raw_entry["name"]),
        "keywords": kws or raw_entry["keywords"] or [raw_entry["name"]],
        "content":  content,
        "comment":  str(parsed.get("comment") or ""),
    }


# ============================================================
#  第五步：組裝 SillyTavern lorebook 格式
# ============================================================

def _build_lorebook_entry(uid: int, entry: dict, order: int) -> dict:
    """
    組裝單一條目。

    欄位與預設值取自 SillyTavern 1.20.1 的 newWorldInfoEntryDefinition
    （public/scripts/world-info.js）。注意這是世界書檔案的格式，
    和角色卡內嵌 character_book 的 keys / enabled / insertion_order 不同，
    匯入時不會互相轉換。
    """
    name    = entry["name"]
    remark  = entry.get("comment", "")
    return {
        "uid":            uid,
        "key":            entry["keywords"],
        "keysecondary":   [],
        # comment 是編輯器裡顯示的條目標題，不會送給模型
        "comment":        f"{name}｜{remark}" if remark and remark != name else name,
        "content":        entry["content"],
        "constant":       False,
        "vectorized":     False,
        "selective":      True,
        "selectiveLogic": 0,        # AND_ANY
        "addMemo":        True,     # 顯示 comment
        "order":          order,
        "position":       0,        # 角色設定之前
        "disable":        False,
        "ignoreBudget":     False,
        "excludeRecursion": False,
        "preventRecursion": False,
        "matchPersonaDescription":   False,
        "matchCharacterDescription": False,
        "matchCharacterPersonality": False,
        "matchCharacterDepthPrompt": False,
        "matchScenario":             False,
        "matchCreatorNotes":         False,
        "delayUntilRecursion": 0,
        "probability":     100,
        "useProbability":  True,
        "depth":           4,
        "outletName":      "",
        "group":           "",
        "groupOverride":   False,
        "groupWeight":     100,
        "scanDepth":       None,
        "caseSensitive":   None,
        "matchWholeWords": None,
        "useGroupScoring": None,
        "automationId":    "",
        "role":            0,
        "sticky":          None,
        "cooldown":        None,
        "delay":           None,
        "triggers":        [],
        "displayIndex":    uid,
    }


def build_lorebook(entries: list[dict], order: int) -> dict:
    """
    將同一 type 的條目組裝成 SillyTavern 世界書檔案。
    世界書名稱由檔名決定，不寫在內容裡。
    """
    return {
        "entries": {
            str(uid): _build_lorebook_entry(uid, entry, order)
            for uid, entry in enumerate(entries)
        }
    }


# ============================================================
#  主流程
# ============================================================

@usage.step("世界書生成")
def main():
    load_config()

    # 路徑
    wb_response_dir  = Path(get("wb_response_dir",      "data/responses/worldbook"))
    wb_output_dir    = Path(get("worldbook_output_dir",  "data/worldbook"))
    progress_file    = get("wb_gen_progress_file",       "data/progress_worldbook_gen.json")
    ensure_dirs(wb_output_dir)

    # 設定
    novel_title     = get("novel_title",        "未命名小說")
    pro_model       = get("pro_model")
    whitelist       = get("worldbook_type_whitelist", []) or []
    thinking_mode   = get("analyze_thinking_mode", "auto")
    if thinking_mode in ("false", False):
        thinking_mode = False
    sleep_interval  = float(get("api_sleep_interval", 2))

    # 優先級設定（config 可覆蓋）
    cfg_order = get("worldbook_insertion_order", {}) or {}
    insertion_order_map = {**DEFAULT_INSERTION_ORDER, **cfg_order}

    # 驗證必要設定
    require_settings("pro_api_key", "pro_api_base", "pro_model")

    if not wb_response_dir.exists():
        raise StepError(f"找不到 {wb_response_dir}，請先執行步驟 02b 擷取世界書資料")

    client = make_analyze_client()

    # ── 第一步：收集並合併原始條目 ─────────────────────────
    log.section("第一步：收集並合併原始世界書條目")
    collected = collect_raw_entries(wb_response_dir)

    if not collected:
        raise StepError("沒有找到任何世界書條目，請確認步驟 02b 已成功執行")

    log.success(f"收集完成：{len(collected)} 個唯一條目")
    all_keys = set(collected)  # 篩選前的完整清單，暫時排除的類型不該丟失進度

    # ── 第二步：白名單篩選 ─────────────────────────────────
    if whitelist:
        log.section("第二步：白名單篩選")
        collected = apply_whitelist(collected, whitelist)
        if not collected:
            raise StepError("白名單篩選後沒有任何條目，請確認 worldbook_type_whitelist 設定")
    else:
        log.info("白名單為空，處理全部 type")

    # ── 第三步：合併同義條目 ───────────────────────────────
    if get("worldbook_merge", True):
        log.section("第三步：合併同義條目")
        collected = merge_synonyms(collected, wb_output_dir / "_merge_cache.json")

    # ── 第四步：生成條目（含斷點續傳）─────────────────────
    log.section(f"第四步：生成世界書條目（共 {len(collected)} 個）")

    # 已生成條目的快取必須長期保留：重跑時只會生成缺少的條目，
    # 輸出檔則由快取中的全部條目重新組成
    cache_path = wb_output_dir / "_generation_cache.json"
    generated: dict[str, dict] = {}
    if cache_path.exists():
        try:
            generated = read_json(cache_path)
            log.debug(f"從快取讀回 {len(generated)} 個已生成條目")
        except (OSError, ValueError) as e:
            log.warning(f"快取讀取失敗，將重新生成全部條目：{e}")

    tracker = ProgressTracker(progress_file)
    tracker.clean_stale(all_keys)

    # 原始資料有變（例如新增章節）的條目需要重新生成
    fingerprints = {
        pkey: text_fingerprint(json.dumps(entry, ensure_ascii=False, sort_keys=True))
        for pkey, entry in collected.items()
    }
    pending = [
        pkey for pkey, fp in fingerprints.items()
        if pkey not in generated or not tracker.is_done(pkey, fp)
    ]
    already_done = len(collected) - len(pending)

    log.info(f"已完成：{already_done} 個（跳過）｜待處理：{len(pending)} 個")

    success_count = 0
    failed_count  = 0

    def generate(pkey: str) -> dict | None:
        result = generate_entry(
            pkey=pkey,
            raw_entry=collected[pkey],
            client=client,
            pro_model=pro_model,
            thinking_mode=thinking_mode,
        )
        time.sleep(sleep_interval)
        return result

    def save(pkey: str, result: dict | None):
        nonlocal success_count, failed_count
        entry_name = collected[pkey]["name"]
        if result is not None:
            generated[pkey] = result
            # 先寫快取再標記完成，中途中斷也不會出現「已完成但沒有內容」
            write_json(cache_path, generated)
            tracker.mark_success(pkey, fingerprints[pkey])
            log.success(f"✓ {entry_name}")
            success_count += 1
        else:
            tracker.mark_failed(pkey, "生成失敗")
            log.warning(f"✗ {entry_name}（跳過）")
            failed_count += 1

    parallel.run(pending, generate, save, desc="生成世界書條目")

    # ── 第五步：按 type 分檔輸出 ───────────────────────────
    log.section("第五步：輸出世界書檔案")

    # 按 type 分組
    by_type: dict[str, list[dict]] = defaultdict(list)
    for pkey, raw_entry in collected.items():
        if pkey in generated:
            by_type[raw_entry["type"]].append(generated[pkey])

    output_files = []
    for entry_type, entries in by_type.items():
        type_zh   = TYPE_ZH.get(entry_type, entry_type)
        filename  = safe_filename(f"{novel_title}_{type_zh}") + ".json"
        out_path  = wb_output_dir / filename

        lorebook = build_lorebook(
            entries=entries,
            order=int(insertion_order_map.get(entry_type, 100)),
        )
        write_json(out_path, lorebook)
        output_files.append(filename)
        log.success(f"✓ {filename}（{len(entries)} 個條目）")

    # 統計
    log.section("世界書生成完成")
    log.success(f"本次生成：{success_count} 個條目｜沿用先前結果：{already_done} 個")
    log.info(f"輸出檔案：{output_files}")
    log.info(f"所有世界書已儲存至 {wb_output_dir}/")
    if failed_count:
        raise StepError(
            f"{failed_count} 個條目生成失敗，重跑此步驟只會補處理失敗的條目"
        )


if __name__ == "__main__":
    main()
