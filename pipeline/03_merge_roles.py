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
from core.config import get, load_config
from core.errors import StepError
from core.file_utils import (
    read_json, write_json, list_files,
    safe_filename, ensure_dirs,
)
from core.prompts import build_alias_messages
import core.logger as log


# ============================================================
#  第一步：收集所有角色原始資料
# ============================================================

def collect_all_characters(char_response_dir: Path) -> dict[str, list]:
    """
    讀取所有 chunk 的擷取結果，
    回傳 {名字: [條目1, 條目2, ...]} 的原始對應表。
    每個條目保留來源 chunk 標記。
    """
    raw: dict[str, list] = defaultdict(list)

    response_files = list_files(char_response_dir, "*.json")
    if not response_files:
        return {}

    for rf in log.progress(response_files, desc="讀取擷取結果", unit="個"):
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

    for canonical, entries in merged.items():
        # 不同稱呼的條目交錯排回章節順序，生成角色卡時才能判斷角色的前後變化
        entries.sort(key=lambda e: (len(e.get("來源", "")), e.get("來源", "")))
        # 在每個條目中記錄原始名字（方便追蹤）
        for entry in entries:
            if "原始名字" not in entry:
                entry["原始名字"] = entry.get("name", canonical)
            entry["標準化名字"] = canonical

    return dict(merged)


# ============================================================
#  第四步：次要角色篩選
# ============================================================

def split_minor_roles(
    raw: dict[str, list],
    threshold: int,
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
        if len(entries) >= threshold:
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
#  主流程
# ============================================================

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

    log.success(f"收集完成：{len(raw)} 個不同名字")

    # ── 第二步：別名合併 ───────────────────────────────────
    log.section("第二步：別名合併")

    names = sorted(raw, key=lambda n: len(raw[n]), reverse=True)

    if alias_merge:
        alias_map, _ = build_alias_map(names, build_profiles(raw), build_alias_messages)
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
    chunk_count = len(list_files(char_response_dir, "*.json"))
    if threshold > 1 and chunk_count == 1:
        # 只有一個 chunk 時每個角色都只會出現一次，門檻沒有意義
        log.info("全文只有一個 chunk，不篩選次要角色")
        threshold = 0
    major, minor = split_minor_roles(merged, threshold)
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
