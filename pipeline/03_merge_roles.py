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

import time
from collections import defaultdict
from pathlib import Path

from core.config import get, load_config, max_tokens_for, require_settings
from core.errors import StepError
from core.file_utils import (
    read_json, write_json, list_files,
    safe_filename, ensure_dirs,
)
from core.api_client import (
    make_extract_client, make_analyze_client,
    call_api, parse_json_response,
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


def detect_aliases_batch(
    profiles: list[dict],
    client,
    model: str,
    analyze_client,
    pro_model: str,
    thinking_mode,
    max_tokens: int | None,
) -> list[dict] | None:
    """
    送一批角色給模型判斷別名關係。
    回傳 [{"canonical": ..., "aliases": [...]}, ...] 或 None（失敗）。
    """
    raw = call_api(
        client=client,
        model=model,
        messages=build_alias_messages(profiles),
        temperature=0.1,   # 低溫度，減少模型隨機合併
        max_tokens=max_tokens,
        thinking_mode=thinking_mode,
    )

    if raw is None:
        return None

    parsed = parse_json_response(
        raw, analyze_client, pro_model,
        accept=lambda d: isinstance(d, list) and bool(d) and all(
            isinstance(g, dict) and "canonical" in g for g in d
        ),
    )
    if not isinstance(parsed, list):
        log.warning("別名判斷：模型回傳格式異常，此批次跳過合併")
        return None

    return parsed


def _apply_groups(result: list, batch: list[str], alias_map: dict[str, str]):
    """
    將一批判斷結果併入 alias_map。

    只採用批次中真實存在的名字，忽略模型自行編造的；
    同一個名字被放進多個群組時以第一次為準，避免把兩個角色串在一起。
    """
    known = set(batch)
    used: set[str] = set()

    for group in result:
        if not isinstance(group, dict):
            continue
        aliases = group.get("aliases")
        candidates = [group.get("canonical")] + (aliases if isinstance(aliases, list) else [])

        members: list[str] = []
        for raw_name in candidates:
            name = str(raw_name or "").strip()
            if name in known and name not in used:
                used.add(name)
                members.append(name)
        if not members:
            continue

        # members[0] 是模型選的主名（不存在時為第一個有效別名）
        canonical = alias_map[members[0]]
        merged_roots = {alias_map[m] for m in members}
        for name, root in alias_map.items():
            if root in merged_roots:
                alias_map[name] = canonical


def build_alias_map(
    names: list[str],
    profiles: dict[str, dict],
    client,
    model: str,
    analyze_client,
    pro_model: str,
    thinking_mode,
    max_tokens: int | None,
    batch_size: int,
    sleep_interval: float,
) -> dict[str, str]:
    """
    分批對所有名字進行別名判斷，
    回傳 {任意名字: 主名} 的對應表。

    names 應依重要性（出現次數）由高到低排序。從第二批起會附上
    前面最重要的主名一起判斷，否則跨批次的別名永遠不會被合併。
    """
    alias_map: dict[str, str] = {name: name for name in names}

    batches = [names[i:i+batch_size] for i in range(0, len(names), batch_size)]
    log.info(f"別名判斷：{len(names)} 個名字，分 {len(batches)} 批處理")

    for i, new_names in enumerate(log.progress(batches, desc="別名判斷", unit="批"), 1):
        seen = names[:(i - 1) * batch_size]
        anchors = list(dict.fromkeys(alias_map[n] for n in seen))[:batch_size]
        batch = anchors + new_names
        log.debug(f"第 {i}/{len(batches)} 批（{len(batch)} 個名字）")

        result = detect_aliases_batch(
            profiles=[profiles[n] for n in batch],
            client=client,
            model=model,
            analyze_client=analyze_client,
            pro_model=pro_model,
            thinking_mode=thinking_mode,
            max_tokens=max_tokens,
        )

        if result is None:
            log.warning(f"第 {i} 批別名判斷失敗，此批名字各自獨立保留")
        else:
            _apply_groups(result, batch, alias_map)

        if i < len(batches):
            time.sleep(sleep_interval)

    return alias_map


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
    alias_model_key  = get("alias_merge_model", "extract")  # "extract" | "analyze"
    batch_size       = int(get("alias_merge_batch_size", 50))
    threshold        = int(get("minor_role_threshold", 3))
    sleep_interval   = float(get("api_sleep_interval", 2))

    # 模型設定
    model     = get("model")
    pro_model = get("pro_model")
    thinking_mode = get("extract_thinking_mode", "auto")
    if thinking_mode in ("false", False):
        thinking_mode = False

    require_settings(
        "api_key", "api_base", "model",
        "pro_api_key", "pro_api_base", "pro_model",
    )

    # 別名判斷用哪個模型
    if alias_model_key == "analyze":
        alias_client = make_analyze_client()
        alias_model  = pro_model
        alias_thinking = get("analyze_thinking_mode", "auto")
        if alias_thinking in ("false", False):
            alias_thinking = False
        log.info("別名判斷：使用高性能模型")
    else:
        alias_client = make_extract_client()
        alias_model  = model
        alias_thinking = thinking_mode
        log.info("別名判斷：使用性價比模型")

    # 高性能模型客戶端（JSON 修復用）
    analyze_client = make_analyze_client()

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
        alias_map = build_alias_map(
            names=names,
            profiles=build_profiles(raw),
            client=alias_client,
            model=alias_model,
            analyze_client=analyze_client,
            pro_model=pro_model,
            thinking_mode=alias_thinking,
            max_tokens=max_tokens_for(
                "analyze" if alias_model_key == "analyze" else "extract"
            ),
            batch_size=batch_size,
            sleep_interval=sleep_interval,
        )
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
