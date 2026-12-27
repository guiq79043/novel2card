# core/aliases.py
# 同義名稱合併：讓模型判斷哪些名稱指的是同一個對象。
# 角色別名（03）與世界書條目（05）共用。

import time
from typing import Callable

import core.logger as log
from core.api_client import (
    make_extract_client, make_analyze_client,
    call_api, parse_json_response,
)
from core.config import get, max_tokens_for, require_settings


def _is_group_list(data) -> bool:
    """JSON 搶救用：判斷解析出的片段是不是完整的分組結果。"""
    return isinstance(data, list) and bool(data) and all(
        isinstance(g, dict) and "canonical" in g for g in data
    )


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
    build_messages: Callable[[list[dict]], list[dict]],
    known: dict[str, str] | None = None,
) -> tuple[dict[str, str], set[str]]:
    """
    分批判斷 names 中哪些是同義名稱。
    回傳 ({任意名稱: 主名}, 判斷失敗的名稱)；判斷失敗的名稱各自獨立。

    names 應依重要性由高到低排序。每一批都會附上先前最重要的主名一起判斷，
    否則跨批次的同義名稱永遠不會被合併。
    known 為先前的判斷結果，其中的名稱不再重新詢問。

    使用哪個模型由 alias_merge_model 決定。
    """
    # pro 模型用於修復損壞的 JSON
    require_settings(
        "api_key", "api_base", "model",
        "pro_api_key", "pro_api_base", "pro_model",
    )
    role   = "analyze" if get("alias_merge_model", "extract") == "analyze" else "extract"
    client = make_analyze_client() if role == "analyze" else make_extract_client()
    model  = get("pro_model" if role == "analyze" else "model")
    batch_size     = max(1, int(get("alias_merge_batch_size", 50)))
    sleep_interval = float(get("api_sleep_interval", 2))

    name_set  = set(names)
    alias_map = {name: name for name in names}
    alias_map.update({
        name: root for name, root in (known or {}).items()
        if name in name_set and root in name_set
    })
    judged  = [n for n in names if known and n in known and known[n] in name_set]
    new     = [n for n in names if n not in set(judged)]
    batches = [new[i:i + batch_size] for i in range(0, len(new), batch_size)]
    failed: set[str] = set()

    if batches:
        log.info(f"同義名稱判斷：{len(new)} 個名稱，分 {len(batches)} 批處理")

    for i, batch_new in enumerate(log.progress(batches, desc="同義名稱判斷", unit="批"), 1):
        anchors = list(dict.fromkeys(alias_map[n] for n in judged))[:batch_size]
        batch   = anchors + batch_new

        result = None
        if len(batch) > 1:
            raw = call_api(
                client=client,
                model=model,
                messages=build_messages([profiles[n] for n in batch]),
                temperature=0.1,   # 低溫度，減少模型隨機合併
                max_tokens=max_tokens_for(role),
                thinking_mode=get(f"{role}_thinking_mode", "auto"),
            )
            if raw is not None:
                result = parse_json_response(
                    raw, make_analyze_client(), get("pro_model"), _is_group_list
                )
            if isinstance(result, list):
                _apply_groups(result, batch, alias_map)
            else:
                log.warning(f"第 {i} 批同義名稱判斷失敗，此批名稱各自獨立保留")
                failed.update(batch_new)

        judged += batch_new
        if i < len(batches):
            time.sleep(sleep_interval)

    return alias_map, failed
