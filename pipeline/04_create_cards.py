# pipeline/04_create_cards.py
# 角色卡生成模組
#
# 讀取 data/roles_json/ 的角色資料，
# 使用高性能模型生成符合 chara_card_v3 規範的 SillyTavern 角色卡。
#
# 成功 → data/cards/{角色名}.json
# 失敗 → data/cards_draft/{角色名}.json（草稿卡，保留原始資料供手動補完）

import json
import re
import time
from pathlib import Path

from core.config import get, load_config, max_tokens_for, require_settings
from core.errors import StepError
from core.file_utils import (
    read_json, write_json, list_files,
    chunk_number, safe_filename, ensure_dirs,
)
from core.api_client import (
    make_analyze_client, call_api,
    parse_json_response,
)
from core.prompts import (
    CHARACTER_FIELDS, CHARACTER_LIST_FIELDS, MOTIVES_NOTE, build_card_messages,
    build_greeting_messages, build_polish_messages, greeting_styles,
)
from core.language import script_of
from core.polish import apply_rewrites, find_issues, parse_rewrites, strip_drafts
import core.logger as log
import core.parallel as parallel
import core.usage as usage


# ============================================================
#  chara_card_v3 結構建構
# ============================================================

def build_chara_card_v3(data: dict, novel_title: str, creator: str) -> dict:
    """
    將模型回傳的 dict 包裝成完整的 chara_card_v3 格式。
    確保所有欄位存在且型別正確。
    """
    base_tags  = [novel_title, "novel2card", "自動生成"]
    model_tags = data.get("tags", [])
    if isinstance(model_tags, list):
        all_tags = base_tags + [t for t in model_tags if t not in base_tags]
    else:
        all_tags = base_tags

    return {
        "spec": "chara_card_v3",
        "spec_version": "3.0",
        "data": {
            # 核心欄位
            "name":        _safe_str(data.get("name",        "未命名角色")),
            "description": _safe_str(data.get("description", "")),
            "personality": _safe_str(data.get("personality", "")),
            "scenario":    _safe_str(data.get("scenario",    "")),

            # SillyTavern 正確欄位名稱是 first_mes
            "first_mes":   _safe_str(data.get("first_mes",   "")),

            # 對話範例（傳統格式）
            "mes_example": normalize_examples(
                _safe_str(data.get("mes_example", "")), _safe_str(data.get("name", ""))
            ),

            # 規範要求的陣列欄位
            "alternate_greetings":  [],
            "group_only_greetings": [],

            # 補充欄位
            "creator_notes":             _safe_str(data.get("creator_notes",             "由 novel2card 自動生成")),
            "system_prompt":             _safe_str(data.get("system_prompt",             "")),
            "post_history_instructions": _safe_str(data.get("post_history_instructions", "")),

            # 元資料
            "tags":              all_tags,
            "creator":           creator,
            "character_version": "1.0",

            # 擴充欄位
            "extensions": {},
        },
    }


def normalize_examples(text: str, name: str) -> str:
    """
    整理對話範例的格式：說話者統一成 {{user}}: / {{char}}:，每段以獨立一行的 <START> 開頭。
    SillyTavern 靠 <START> 分段，模型漏寫或寫成全形冒號時在這裡補正。
    """
    text = re.sub(r"[ \t]*<start>\s*", "\n<START>\n", text, flags=re.IGNORECASE).strip()
    speaker = r"\{\{char\}\}" + (f"|{re.escape(name)}" if name else "")
    text = re.sub(rf"^[ \t]*(?:{speaker})[ \t]*[：:][ \t]*", "{{char}}: ", text, flags=re.MULTILINE)
    text = re.sub(r"^[ \t]*\{\{user\}\}[ \t]*[：:][ \t]*", "{{user}}: ", text, flags=re.MULTILINE)
    text = re.sub(r"\n{2,}<START>", "\n<START>", text)
    if "{{char}}: " in text and not text.startswith("<START>"):
        text = "<START>\n" + text
    return text


def _safe_str(val) -> str:
    if val is None:
        return ""
    if isinstance(val, list):  # 要求條列時，模型有時會回傳陣列
        return "\n".join(str(v) for v in val)
    return str(val)


def _entry_lines(entry: dict) -> list[str]:
    """將一筆擷取資料轉成「標籤：內容」的文字行，略過空欄位。"""
    lines = []
    aliases = entry.get("aliases") or []
    if aliases:
        lines.append(f"別名：{'、'.join(aliases)}")
    for key, label in CHARACTER_FIELDS.items():
        value = entry.get(key)
        if not value:
            continue
        if isinstance(value, list):
            value = "".join(f"\n  - {v}" for v in value)
        lines.append(f"{label}：{value}")
    return lines


# ============================================================
#  草稿卡建構（生成失敗時的備援）
# ============================================================

def build_draft_card(character_name: str, entries: list, novel_title: str) -> dict:
    """
    生成失敗時，將原始角色資料包裝成草稿卡。
    格式符合 chara_card_v3，內容欄位保留原始擷取資料，
    讓使用者手動補完後可直接導入 SillyTavern。
    """
    raw_parts = []
    for i, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            continue
        lines = [f"【資料來源 {i}：{entry.get('來源', '未知')}】", *_entry_lines(entry)]
        if len(lines) > 1:
            raw_parts.append("\n".join(lines))

    for field, label in (("changes", "狀態變化"), ("motives", "動機")):
        if lines := timeline(entries, field):
            raw_parts.append(f"【{label}】\n" + "\n".join(lines))

    raw_description = "\n\n".join(raw_parts) if raw_parts else "（無原始資料）"

    return {
        "spec": "chara_card_v3",
        "spec_version": "3.0",
        "_draft": True,
        "_draft_reason": "角色卡自動生成失敗，請手動補完各欄位後刪除 _draft 開頭的欄位",
        "data": {
            "name":        character_name,
            "description": f"[草稿 - 請補完]\n\n{raw_description}",
            "personality": "[草稿 - 請補完性格描述]",
            "scenario":    "[草稿 - 請補完情境設定]",
            "first_mes":   "[草稿 - 請補完開場白]",
            "mes_example": "<START>\n{{user}}: [草稿 - 請補完]\n{{char}}: [草稿 - 請補完]",
            "alternate_greetings":       [],
            "group_only_greetings":      [],
            "creator_notes":             "此為草稿卡，由 novel2card 在生成失敗時自動建立",
            "system_prompt":             "",
            "post_history_instructions": "",
            "tags":              [novel_title, "novel2card", "草稿", "待補完"],
            "creator":           "novel2card",
            "character_version": "draft",
            "extensions":        {},
        },
    }


# ============================================================
#  角色資料整合（送給模型前的前處理）
# ============================================================

def build_character_summary(entries: list, character_name: str) -> str:
    """將多筆角色擷取記錄整合成結構化文字，送給模型生成角色卡。"""
    parts = []
    for i, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            continue
        lines = [f"=== 段落 {i} ===", *_entry_lines(entry)]
        if len(lines) > 1:
            parts.append("\n".join(lines))

    for field, label in (
        ("changes", "狀態變化（由先到後，最後的是現在）"), ("motives", "動機（由先到後）"),
    ):
        if lines := timeline(entries, field):
            parts.append(f"=== {label} ===\n" + "\n".join(lines))

    if not parts:
        return f"角色名稱：{character_name}\n（無詳細資料）"

    return f"角色名稱：{character_name}\n\n" + "\n\n".join(parts)


def timeline(entries: list, field: str) -> list[str]:
    """將各段落的狀態變化（changes）或動機（motives）依故事順序排列。"""
    return [
        f"- 段落 {i}：{text}"
        for i, entry in enumerate(entries, 1) if isinstance(entry, dict)
        for text in entry.get(field) or []
    ]


def entries_until(entries: list, last_chunk: int) -> list:
    """只保留第 last_chunk 段（含）以前的資料，0 = 全部。手動加入、沒有來源的條目一律保留。"""
    if last_chunk <= 0:
        return entries

    return [
        e for e in entries
        if not isinstance(e, dict) or chunk_number(e.get("來源")) <= last_chunk
    ]


# ============================================================
#  資料量控制（limit_character_data）
# ============================================================

# 各欄位分到的篇幅比例。片段和台詞最能看出個性，分到最多
_FIELD_WEIGHTS = {"moments": 3, "motives": 3, "quotes": 2}


def _spread(texts: list[str], budget: int) -> set[int]:
    """在篇幅內平均挑選前、中、後期的項目，回傳選中的位置。一定包含最後一項。"""
    last = len(texts) - 1
    for count in range(len(texts), 1, -1):
        picked = {round(i * last / (count - 1)) for i in range(count)}
        if sum(len(texts[i]) for i in picked) <= budget:
            return picked
    return {last}


def limit_entries(entries: list, max_chars: int) -> list:
    """
    資料太長時，由程式挑選要送給模型的內容。

    只挑選、不改寫：留下的都是擷取時的原句。先去掉完全重複的內容，
    仍然太長的欄位再從故事前、中、後期平均挑選。狀態變化一律完整保留。
    """
    # 每個欄位的所有內容：{欄位: [(第幾筆, 內容)]}。重複的只留最後一次，因為後面的狀態較新
    fields: dict[str, list[tuple[int, str]]] = {}
    for field in ("aliases", *CHARACTER_FIELDS, "motives"):
        latest: dict[str, int] = {}
        for index, entry in enumerate(entries):
            value = entry.get(field) if isinstance(entry, dict) else None
            for text in value if isinstance(value, list) else [value]:
                if text:
                    latest.pop(str(text), None)
                    latest[str(text)] = index
        fields[field] = [(index, text) for text, index in latest.items()]

    # 篇幅夠用的欄位全部保留，把沒用完的額度讓給其他欄位
    sizes = {f: sum(len(t) for _, t in items) for f, items in fields.items()}
    budget = max_chars - sizes.pop("aliases")
    while sizes:
        weight = sum(_FIELD_WEIGHTS.get(f, 1) for f in sizes)
        share  = {f: max(0, budget) * _FIELD_WEIGHTS.get(f, 1) // weight for f in sizes}
        fits   = [f for f in sizes if sizes[f] <= share[f]]
        if not fits:
            for field in sizes:
                items = fields[field]
                picked = _spread([t for _, t in items], share[field])
                fields[field] = [item for i, item in enumerate(items) if i in picked]
            break
        for field in fits:
            budget -= sizes.pop(field)

    keep = {(field, index, text) for field, items in fields.items() for index, text in items}
    limited = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            limited.append(entry)
            continue
        entry = dict(entry)
        for field in fields:
            value = entry.get(field)
            if field in ("aliases", "motives") or field in CHARACTER_LIST_FIELDS:
                values = value if isinstance(value, list) else [value] if value else []
                entry[field] = [v for v in values if (field, index, str(v)) in keep]
            elif (field, index, str(value)) not in keep:
                entry[field] = ""
        limited.append(entry)
    return limited


# ============================================================
#  欄位驗證與補完
# ============================================================

_REQUIRED_FIELDS = [
    "name", "description", "personality",
    "scenario", "first_mes", "mes_example",
]


def validate_and_patch(data: dict, character_name: str) -> bool:
    """
    檢查必要欄位，缺少或空白時填入佔位文字（不直接失敗）。
    回傳 True 代表資料基本可用。
    """
    if not isinstance(data, dict):
        log.error(f"{character_name}：模型回傳非 dict 格式")
        return False

    for field in _REQUIRED_FIELDS:
        val = data.get(field)
        if not val or not str(val).strip():
            log.warning(f"{character_name}：欄位 '{field}' 缺失，已填入佔位文字")
            data[field] = f"[待補完：{field}]"

    return True


# ============================================================
#  單一角色卡生成
# ============================================================

def process_single_character(
    character_name: str,
    entries: list,
    client,
    pro_model: str,
    novel_title: str,
    creator: str,
    thinking_mode,
) -> dict | None:
    """
    對單一角色執行角色卡生成。
    成功回傳 chara_card_v3 dict，失敗回傳 None。
    """
    summary = build_character_summary(entries, character_name)
    max_chars = int(get("character_data_max_chars", 30000) or 0)
    if get("limit_character_data", False) and 0 < max_chars < len(summary):
        original = len(summary)
        entries = limit_entries(entries, max_chars)
        summary = build_character_summary(entries, character_name)
        log.info(f"{character_name}：資料 {original:,} 字，挑選後 {len(summary):,} 字")

    source = json.dumps(entries, ensure_ascii=False)
    raw_content = call_api(
        client=client,
        model=pro_model,
        messages=build_card_messages(
            character_name, summary, bool(timeline(entries, "changes")), source,
            bool(timeline(entries, "motives")),
        ),
        temperature=0.5,
        max_tokens=max_tokens_for("analyze"),
        thinking_mode=thinking_mode,
        source=source,
    )

    if raw_content is None:
        log.error(f"{character_name}：API 呼叫失敗")
        return None

    parsed = parse_json_response(
        raw_content, client, pro_model,
        accept=lambda d: isinstance(d, dict) and "description" in d,
    )
    if parsed is None:
        log.error(f"{character_name}：JSON 解析徹底失敗")
        return None

    if not validate_and_patch(parsed, character_name):
        return None

    motivation = parsed.get("motivation") or []
    if isinstance(motivation, str):
        motivation = motivation.splitlines()
    motivation = [line for m in motivation if (line := _safe_str(m).strip().lstrip("-• "))]
    # 模型可能把格式範例照抄回來
    motivation = [f"- {line}" for line in motivation if "小時候挨過餓" not in line or "挨過餓" in source]
    if motivation:
        note = MOTIVES_NOTE.get(script_of(source), MOTIVES_NOTE["traditional"])
        parsed["personality"] = f"{_safe_str(parsed['personality']).strip()}\n\n" + "\n".join([*motivation, note])

    card = build_chara_card_v3(parsed, novel_title, creator)
    data = card["data"]
    styles = greeting_styles()
    with usage.step("開場白"):
        if get("draft_review", False):  # 主要開場白也用草稿模式重寫，失敗則保留原本的
            first = generate_greetings(data, styles[:1], [], client, pro_model, thinking_mode)
            data["first_mes"] = first[0] if first else data["first_mes"]
        data["alternate_greetings"] = generate_greetings(
            data, styles[1:], [data["first_mes"]], client, pro_model, thinking_mode
        )
    if get("polish_cards", False):
        with usage.step("口癖修補"):
            polish_card(data, client, pro_model, thinking_mode)
    return card


def generate_prose(
    messages: list[dict], client, pro_model: str, thinking_mode, source: str,
) -> str | None:
    """生成一篇純文字。草稿模式下只回傳定稿；格式錯亂時重試一次。"""
    for _ in range(2):
        text = call_api(
            client=client,
            model=pro_model,
            messages=messages,
            temperature=0.8,
            max_tokens=max_tokens_for("analyze"),
            thinking_mode=thinking_mode,
            source=source,
        )
        if not text or not get("draft_review", False):
            return text
        final = strip_drafts(text)
        if final:
            return final
        log.warning("草稿模式的輸出格式錯亂，無法取出定稿")
    return None


def polish_card(data: dict, client, pro_model: str, thinking_mode):
    """由程式找出口癖句子，只讓模型改寫那幾句。沒有問題就不送請求。"""
    texts  = [data["first_mes"], *data["alternate_greetings"], data["mes_example"]]
    issues = find_issues(texts)
    if not issues:
        return
    raw = call_api(
        client=client,
        model=pro_model,
        messages=build_polish_messages(texts, issues),
        temperature=0.5,
        max_tokens=max_tokens_for("analyze"),
        thinking_mode=thinking_mode,
        source="".join(texts),
    )
    texts, changed = apply_rewrites(texts, issues, parse_rewrites(raw or "", len(issues)))
    data["first_mes"], *data["alternate_greetings"], data["mes_example"] = texts
    log.info(f"{data['name']}：找到 {len(issues)} 句口癖，改寫 {changed} 句")


def generate_greetings(
    card_data: dict, styles: list[str], existing: list[str],
    client, pro_model: str, thinking_mode,
) -> list[str]:
    """依 styles 各寫一則開場白，後面的會避開前面的寫法。失敗的略過，不影響角色卡本身。"""
    greetings = []
    for style in styles:
        text = generate_prose(
            build_greeting_messages(card_data, style, [*existing, *greetings]),
            client, pro_model, thinking_mode,
            card_data["description"] + card_data["personality"],
        )
        if text:
            greetings.append(text)
        else:
            log.warning(f"{card_data['name']}：開場白生成失敗，已略過（{style}）")
    return greetings


# ============================================================
#  主流程
# ============================================================

@usage.step("角色卡生成")
def main():
    load_config()

    # 路徑
    role_dir  = Path(get("role_output_dir",  "data/roles_json"))
    card_dir  = Path(get("card_output_dir",  "data/cards"))
    draft_dir = Path(get("draft_card_dir",   "data/cards_draft"))
    ensure_dirs(card_dir, draft_dir)

    # 設定
    pro_model       = get("pro_model")
    novel_title     = get("novel_title",   "未命名小說")
    creator         = get("card_creator",  "novel2card")
    force_overwrite = get("force_overwrite", False)
    last_chunk      = int(get("card_until_chunk", 0) or 0)
    thinking_mode   = get("analyze_thinking_mode", "auto")

    # 驗證必要設定
    require_settings("pro_api_key", "pro_api_base", "pro_model")

    client = make_analyze_client()

    # 排除統計檔
    role_files = [
        f for f in list_files(role_dir, "*.json")
        if f.name != "character_stats.json"
    ]

    if not role_files:
        raise StepError(f"在 {role_dir} 中找不到角色 JSON 檔案，請先執行步驟 03")

    log.section(f"角色卡生成開始｜共 {len(role_files)} 個角色")
    if last_chunk > 0:
        log.info(f"只使用第 {last_chunk} 段以前的資料，檔名會加上「_第{last_chunk}段」")

    sleep_interval = float(get("api_sleep_interval", 2))

    success_count = 0
    skip_count    = 0
    draft_count   = 0
    error_count   = 0

    # 重做指定角色時，只處理這些人，而且一律重新生成
    only = get("only_characters") or []
    if only:
        role_files = [f for f in role_files if f.stem in only]
        force_overwrite = True

    # 先挑出需要生成的角色：{角色名: (資料, 角色卡路徑, 草稿路徑)}
    jobs: dict[str, tuple[list, Path, Path]] = {}
    for role_file in role_files:
        character_name = role_file.stem
        safe_name      = safe_filename(character_name)
        if last_chunk > 0:  # 不同時間點的卡片可以並存
            safe_name += f"_第{last_chunk}段"
        card_path      = card_dir  / f"{safe_name}.json"
        draft_path     = draft_dir / f"{safe_name}.json"

        # 跳過已存在
        if card_path.exists() and not force_overwrite:
            log.debug(f"跳過 {character_name}（已存在）")
            skip_count += 1
            continue

        # 讀取角色資料
        try:
            entries = read_json(role_file)
        except Exception as e:
            log.error(f"{character_name}：讀取失敗 → {e}")
            error_count += 1
            continue

        if not isinstance(entries, list) or len(entries) == 0:
            log.warning(f"{character_name}：資料格式錯誤或為空，跳過")
            error_count += 1
            continue

        entries = entries_until(entries, last_chunk)
        if not entries:
            log.info(f"{character_name}：第 {last_chunk} 段以前尚未出場，跳過")
            skip_count += 1
            continue

        jobs[character_name] = (entries, card_path, draft_path)

    def generate(character_name: str) -> dict | None:
        entries = jobs[character_name][0]
        log.info(f"處理：{character_name}（{len(entries)} 筆來源資料）")
        card = process_single_character(
            character_name=character_name,
            entries=entries,
            client=client,
            pro_model=pro_model,
            novel_title=novel_title,
            creator=creator,
            thinking_mode=thinking_mode,
        )
        time.sleep(sleep_interval)
        return card

    def save(character_name: str, card: dict | None):
        nonlocal success_count, draft_count
        entries, card_path, draft_path = jobs[character_name]
        if card is not None:
            if last_chunk > 0:
                card["data"]["character_version"] = f"第{last_chunk}段"
            write_json(card_path, card)
            draft_path.unlink(missing_ok=True)  # 先前失敗留下的草稿已不需要
            log.success(f"✓ {card['data']['name']} → {card_path.name}")
            success_count += 1
        else:
            draft = build_draft_card(character_name, entries, novel_title)
            write_json(draft_path, draft)
            log.warning(f"✗ {character_name} → 草稿卡已儲存至 {draft_path.name}")
            draft_count += 1

    parallel.run(list(jobs), generate, save, desc="生成角色卡")

    # 統計
    log.section("角色卡生成完成")
    log.success(f"成功：{success_count} 張")
    if skip_count:
        log.info(f"跳過：{skip_count} 個（已存在或尚未出場）")
    if draft_count:
        log.warning(
            f"草稿：{draft_count} 張\n"
            f"  → 請至 {draft_dir}/ 手動補完後即可導入 SillyTavern"
        )
    if error_count:
        log.error(f"錯誤：{error_count} 個（請查看日誌）")
    if (draft_count or error_count) and not (success_count or skip_count):
        raise StepError("沒有任何角色卡生成成功")


if __name__ == "__main__":
    main()
