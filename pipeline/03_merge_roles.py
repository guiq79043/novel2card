# pipeline/03_merge_roles.py
# 角色整合模組
#
# 讀取 02a 輸出的所有角色擷取結果，執行：
#   1. 用模型判斷別名（哪些名字是同一個角色），合併為單一主名
#   2. 統計合併後的出現次數，低於門檻的移至 minor_roles 資料夾
#      （必須先合併：同一角色的次數可能分散在多個稱呼上）
#   3. 將同一角色的所有來源資料整合成一個 JSON 陣列，輸出至 roles_json/
#
# 輸出：
#   data/roles_json/{主名}.json         ← 主要角色（供 04_create_cards 使用）
#   data/roles_json_minor/{名字}.json   ← 次要角色（手動移回才生成卡片）
#   data/roles_json/character_stats.json ← 統計資料（debug 用）

from collections import defaultdict
from pathlib import Path

from core.aliases import build_alias_map
from core.config import focus_groups, get, load_config
from core.errors import StepError
from core.file_utils import (
    chunk_number, read_json, write_json, list_files,
    safe_filename, ensure_dirs,
)
from core.prompts import build_alias_messages
import core.logger as log
import core.usage as usage


# ============================================================
#  第一步：收集所有角色原始資料
# ============================================================

def response_files(directory: Path) -> list[Path]:
    """列出各段的擷取結果；試跑時只取前幾段。"""
    files = list_files(directory, "*.json")
    test_chunks = int(get("test_chunks", 0) or 0)
    if test_chunks > 0:
        files = [f for f in files if chunk_number(f.stem) <= test_chunks]
    return files


def collect_all_characters(char_response_dir: Path) -> dict[str, list]:
    """
    讀取所有 chunk 的擷取結果，
    回傳 {名字: [條目1, 條目2, ...]} 的原始對應表。
    每個條目保留來源 chunk 標記。
    """
    raw: dict[str, list] = defaultdict(list)

    files = response_files(char_response_dir)
    if not files:
        return {}

    for rf in log.progress(files, desc="讀取擷取結果", unit="個"):
        try:
            data = read_json(rf)
        except Exception as e:
            log.warning(f"讀取失敗，跳過：{rf.name} → {e}")
            continue

        if not isinstance(data, dict):
            continue

        chunk_name  = data.get("chunk", rf.stem)
        characters  = data.get("characters", [])

        for char in characters:
            if not isinstance(char, dict):
                continue
            name = str(char.get("name") or "").strip()
            if not name:
                continue
            entry = dict(char)
            entry["來源"] = chunk_name
            raw[name].append(entry)

    return dict(raw)


def apply_focus(
    raw: dict[str, list],
    groups: list[list[str]],
    focus_dir: Path,
) -> dict[str, list]:
    """
    套用 focus_characters：
    - 使用者列出的名稱直接歸到主名，不需要模型判斷
    - 有主角重點擷取結果的 chunk，用它取代第一次擷取的同一角色
    """
    raw = merge_by_alias(raw, {name: g[0] for g in groups for name in g})
    mains = {g[0] for g in groups}

    for rf in response_files(focus_dir):
        data  = read_json(rf)
        chunk = data["chunk"]
        for char in data["characters"]:
            main = char["name"]
            if main not in mains:  # 名單已改但還沒重新擷取
                continue
            entries = raw.get(main, [])
            replaced = [e for e in entries if e["來源"] == chunk]
            aliases = [a for e in (char, *replaced) for a in e.get("aliases") or []]
            entry = {**char, "aliases": list(dict.fromkeys(aliases)), "來源": chunk}
            raw[main] = _story_order([e for e in entries if e["來源"] != chunk] + [entry])
    return raw


def keep_focus_names(alias_map: dict[str, str], groups: list[list[str]]):
    """
    模型判斷之後，確保主角使用指定的主名，且不同的主角沒有被合併在一起。
    """
    claimed: set[str] = set()
    for main in (g[0] for g in groups):
        if main not in alias_map:
            continue
        root = alias_map[main]
        if root in claimed:
            log.warning(f"模型把「{main}」和「{root}」判斷為同一人，依設定維持分開")
            alias_map[main] = main
        else:
            for name, r in alias_map.items():
                if r == root:
                    alias_map[name] = main
        claimed.add(main)


# ============================================================
#  第二步：別名合併（模型判斷）
# ============================================================

def build_profiles(raw: dict[str, list]) -> dict[str, dict]:
    """
    為每個名字整理判斷別名所需的線索。
    只看名字無法分辨「夜哥」是誰，因此附上擷取時記錄的別稱與身份。
    """
    profiles = {}
    for name, entries in raw.items():
        aliases = dict.fromkeys(a for e in entries for a in e.get("aliases") or [])
        aliases.pop(name, None)
        clues = [
            str(e[field])[:80]
            for field in ("background", "relationships")
            for e in entries if e.get(field)
        ]
        profiles[name] = {
            "name":     name,
            "aliases":  list(aliases)[:10],
            "identity": "；".join(dict.fromkeys(clues[:1] + clues[-1:])),
        }
    return profiles


# ============================================================
#  第三步：依別名表合併角色資料
# ============================================================

# 代表第一人稱敘事者，不是真正的別稱
_NARRATOR_NAMES = ("我", "敘事者")


def _story_order(entries: list[dict]) -> list[dict]:
    """依章節順序排列，生成角色卡時才能判斷角色的前後變化。"""
    return sorted(entries, key=lambda e: (len(e.get("來源", "")), e.get("來源", "")))


def merge_by_alias(
    raw: dict[str, list],
    alias_map: dict[str, str],
) -> dict[str, list]:
    """
    根據別名對應表，將各名字的條目合併到主名下。
    回傳 {主名: [所有來源條目]} 的合併結果。
    """
    merged: dict[str, list] = defaultdict(list)

    for name, entries in raw.items():
        canonical = alias_map.get(name, name)
        merged[canonical].extend(entries)

    for canonical in merged:
        merged[canonical] = _story_order(merged[canonical])
        # 在每個條目中記錄原始名字（方便追蹤）
        for entry in merged[canonical]:
            if "原始名字" not in entry:
                entry["原始名字"] = entry.get("name", canonical)
            entry["標準化名字"] = canonical
            # 被合併掉的名字也是別稱，角色卡需要知道
            name, aliases = entry["原始名字"], entry.setdefault("aliases", [])
            if name not in (canonical, *aliases, *_NARRATOR_NAMES):
                aliases.append(name)

    return dict(merged)


# ============================================================
#  第四步：次要角色篩選
# ============================================================

def split_minor_roles(
    raw: dict[str, list],
    threshold: int,
    always_major: set[str] = frozenset(),
) -> tuple[dict[str, list], dict[str, list]]:
    """
    依出現次數（條目總數）將角色分為主要和次要。
    threshold = 0 時停用篩選，全部視為主要。
    回傳 (主要角色dict, 次要角色dict)。
    """
    if threshold <= 0:
        return raw, {}

    major = {}
    minor = {}
    for name, entries in raw.items():
        if len(entries) >= threshold or name in always_major:
            major[name] = entries
        else:
            minor[name] = entries

    if minor:
        log.info(
            f"次要角色篩選：{len(minor)} 個角色出現次數 < {threshold}，"
            f"移至 minor 資料夾"
        )
    return major, minor


# ============================================================
#  額外擷取的資料：狀態變化、動機
# ============================================================

def attach_extra(merged: dict[str, list], response_dir: Path, field: str, label: str):
    """
    將額外擷取的資料（field）附加到對應角色同一個 chunk 的條目上。

    這些資料是獨立擷取的，用的可能是別名，因此以合併後的別名表查找。
    同一個稱呼對應到多人時，選在該 chunk 有出場的；仍無法確定就略過，不亂猜。
    """
    owners: dict[str, set[str]] = defaultdict(set)
    for canonical, entries in merged.items():
        owners[canonical].add(canonical)
        for entry in entries:
            for name in (entry.get("name"), entry.get("原始名字"), *(entry.get("aliases") or [])):
                if name:
                    owners[name].add(canonical)

    count, unknown = 0, set()
    for rf in response_files(response_dir):
        data  = read_json(rf)
        chunk = data["chunk"]
        for item in data["characters"]:
            name = item["name"]
            candidates = {name} if name in merged else owners.get(name, set())
            if len(candidates) > 1:
                candidates = {
                    c for c in candidates if any(e.get("來源") == chunk for e in merged[c])
                }
            if len(candidates) != 1:
                unknown.add(name)
                continue
            canonical = candidates.pop()
            entry = next((e for e in merged[canonical] if e.get("來源") == chunk), None)
            if entry is None:
                entry = {"name": canonical, "aliases": [], "來源": chunk}
                merged[canonical] = _story_order([*merged[canonical], entry])
            entry[field] = [*entry.get(field, []), *item[field]]
            count += len(item[field])

    log.success(f"已附加 {count} 筆{label}")
    if unknown:
        log.warning(f"以下名稱的{label}無法對應到角色，已略過：{'、'.join(sorted(unknown))}")


# ============================================================
#  主流程
# ============================================================

@usage.step("角色整合")
def main():
    load_config()

    # 路徑
    char_response_dir = Path(get("char_response_dir", "data/responses/characters"))
    role_dir          = Path(get("role_output_dir",   "data/roles_json"))
    minor_dir         = Path(get("minor_role_dir",    "data/roles_json_minor"))
    ensure_dirs(role_dir, minor_dir)

    # 設定
    alias_merge      = get("alias_merge", True)
    threshold        = int(get("minor_role_threshold", 2))

    if not char_response_dir.exists():
        raise StepError(f"找不到 {char_response_dir}，請先執行步驟 02a 擷取角色資料")

    # ── 第一步：收集 ───────────────────────────────────────
    log.section("第一步：收集角色擷取結果")
    raw = collect_all_characters(char_response_dir)

    if not raw:
        raise StepError("沒有找到任何角色資料，請確認步驟 02a 已成功執行")

    groups = focus_groups()
    if groups:
        raw = apply_focus(
            raw, groups, Path(get("focus_response_dir", "data/responses/focus"))
        )
        for g in groups:
            if g[0] not in raw:
                log.warning(f"focus_characters 的「{g[0]}」沒有任何資料，請確認名稱是否正確")

    log.success(f"收集完成：{len(raw)} 個不同名字")

    # ── 第二步：別名合併 ───────────────────────────────────
    log.section("第二步：別名合併")

    names = sorted(raw, key=lambda n: len(raw[n]), reverse=True)

    if alias_merge:
        alias_map, _ = build_alias_map(names, build_profiles(raw), build_alias_messages)
        keep_focus_names(alias_map, groups)
        merged = merge_by_alias(raw, alias_map)

        # 統計合併結果
        merged_count = sum(
            1 for name in names
            if alias_map.get(name, name) != name
        )
        log.success(f"別名合併完成：{len(names)} 個名字 → {len(merged)} 個角色（合併了 {merged_count} 個別名）")
    else:
        log.info("alias_merge = false，跳過別名合併")
        merged = raw

    # ── 第三步：次要角色篩選 ───────────────────────────────
    log.section("第三步：次要角色篩選")
    chunk_count = len(response_files(char_response_dir))
    if threshold > 1 and chunk_count == 1:
        # 只有一個 chunk 時每個角色都只會出現一次，門檻沒有意義
        log.info("全文只有一個 chunk，不篩選次要角色")
        threshold = 0
    major, minor = split_minor_roles(merged, threshold, {g[0] for g in groups})
    # 在篩選之後才附加，避免影響出現次數；字典不同但條目共用，合起來處理再分開
    everyone = {**major, **minor}
    for setting, field, label in (
        ("track_changes", "changes", "狀態變化"), ("track_motives", "motives", "動機"),
    ):
        if get(setting, False):
            folder = Path(get(f"{field}_response_dir", f"data/responses/{field}"))
            attach_extra(everyone, folder, field, label)
    major = {name: everyone[name] for name in major}
    minor = {name: everyone[name] for name in minor}
    log.info(f"主要角色：{len(major)} 個｜次要角色：{len(minor)} 個")

    # ── 第四步：輸出 ───────────────────────────────────────
    log.section("第四步：輸出角色資料")

    # 清掉上一次由本步驟產生的檔案；使用者手動移入 role_dir 的不在統計檔中，會保留
    stats_path = role_dir / "character_stats.json"
    if stats_path.exists():
        for name in read_json(stats_path):
            (role_dir / f"{safe_filename(name)}.json").unlink(missing_ok=True)
    for old in list_files(minor_dir, "*.json"):
        old.unlink()

    for name, entries in minor.items():
        write_json(minor_dir / f"{safe_filename(name)}.json", entries)

    stats = {}
    for canonical, entries in log.progress(major.items(), desc="輸出角色資料", unit="個"):
        safe_name = safe_filename(canonical)
        write_json(role_dir / f"{safe_name}.json", entries)
        stats[canonical] = {
            "出現次數": len(entries),
            "來源chunk": list({e.get("來源", "") for e in entries}),
        }

    # 輸出統計檔（供 debug 和 04_create_cards 參考）
    write_json(stats_path, stats)

    log.section("角色整合完成")
    log.success(f"主要角色：{len(major)} 個 → {role_dir}/")
    if minor:
        log.info(
            f"次要角色：{len(minor)} 個 → {minor_dir}/"
            "（手動移回 roles_json/ 才會生成卡片）"
        )
    if not major:
        raise StepError(
            f"沒有角色達到門檻（出現 {threshold} 次），"
            "請調低 config.yaml 的 minor_role_threshold"
        )


if __name__ == "__main__":
    main()
