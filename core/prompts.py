# core/prompts.py
# 所有 Prompt 統一管理。各步驟只呼叫 build_*_messages()，不自行拼接文字。
#
# 共通結構：
#   system → 角色定位、global_hint、共通原則
#   user   → 資料在前（包在 XML 標籤內），任務與輸出格式在後
#            小說可能長達數十萬字，指令放在最後模型才不容易忽略；
#            分開擷取時兩次請求的開頭也完全相同，支援前綴快取的 API 可以重用
#   prompt_layout 可以改變 global_hint 和小說的位置，統一在 _messages() 處理
#
# 撰寫原則：使用者的模型可能不太聰明，規則越多越容易顧此失彼。
#   規則只留真正影響結果的，一條只講一件事；欄位說明直接寫在 JSON 範例裡。
#
# 自定義模板：
#   在下方各個 *_CUSTOM_* 填入「規則」即可，資料與 JSON 格式會自動附上，
#   然後在 config.yaml 把對應的 *_template 設為 custom_1 / custom_2。

import json
import re

from core.config import get
from core.language import language_rule
from core.errors import StepError


# ============================================================
#  自定義模板（只需要填規則）
# ============================================================

EXTRACT_CUSTOM_1 = """
"""

EXTRACT_CUSTOM_2 = """
"""

CARD_CUSTOM_1 = """
"""

CARD_CUSTOM_2 = """
"""

WORLDBOOK_CUSTOM_1 = """
"""

# 文筆要求：套用在開場白與對話範例，用來避開常見的 AI 腔，可自行增減。
# 不宜太長：較弱的模型看到越多禁用的寫法，反而越容易寫出來。
WRITING_RULES = """\
- 不要用「頭也不抬」「抬眼」「頓了頓」「過了一會」來拖節奏
- 不要形容聲音和語氣，例如「聲音很輕」「語氣平淡」，讓台詞自己表現
- 台詞後面的動作只寫看得見的行為，不要解釋這句話的意思或心情
- 不要用「輕輕」「微微」「彷彿」「一絲」
- 不要寫「不急不緩」這種「不…不…」的句子，也不要寫「不是…而是…」
- 敘述不要用破折號「——」"""


# ============================================================
#  共用
# ============================================================

# 角色擷取欄位 → 中文標籤。擷取、整理、草稿卡都以此為準
CHARACTER_FIELDS = {
    "appearance":     "外貌",
    "personality":    "性格",
    "moments":        "具體片段",
    "speech_pattern": "說話方式",
    "quotes":         "原文台詞",
    "relationships":  "人際關係",
    "background":     "背景經歷",
}

# 內容是陣列的欄位，其餘都是字串
CHARACTER_LIST_FIELDS = {"moments", "quotes"}

_JSON_RULES = """\
只輸出 JSON，不要加任何說明。字串裡的引號一律用「」，換行寫成 \\n。"""


_LAYOUTS = ("default", "hint_first", "classic")


def _layout() -> str:
    layout = get("prompt_layout", "default") or "default"
    if layout not in _LAYOUTS:
        raise StepError(f"prompt_layout「{layout}」不存在，可用選項：{'、'.join(_LAYOUTS)}")
    return layout


def _global_hint() -> str:
    return str(get("global_hint", "") or "").strip()


def _system(role: str) -> str:
    """組合 system prompt；global_hint 非空時附在角色定位之後。"""
    hint = _global_hint()
    if not hint or _layout() != "default":
        return role
    return (
        f"{role}\n\n"
        "<使用者指示>\n"
        "以下由使用者提供，優先於其他所有規則：\n"
        f"{hint}\n"
        "</使用者指示>"
    )


def _messages(system: str, user: str) -> list[dict]:
    layout = _layout()
    if layout == "classic" and user.startswith("<小說>\n"):
        # 小說內文可能剛好含有結束標籤，任務說明裡不會有，所以從後面找
        novel, end, task = user.rpartition("</小說>\n\n")
        user = f"{task.replace('以上小說', '以下小說')}\n\n{novel}{end.rstrip()}"
    hint = _global_hint()
    if hint and layout != "default":
        user = (
            "!!!! 最高優先級指示，必須嚴格遵守，優先於以下所有指令 !!!!\n"
            f"{hint}\n"
            "!!!! 最高優先級指示結束 !!!!\n\n"
            f"{user}"
        )
    return [
        {"role": "system", "content": system},
        {"role": "user",   "content": user},
    ]


def _select(setting: str, default: str, templates: dict) -> str:
    """依設定取得模板，並檢查名稱是否存在、自定義模板是否已填寫。"""
    key = get(setting, default) or default
    if key not in templates:
        raise StepError(f"{setting}「{key}」不存在，可用選項：{'、'.join(templates)}")
    template = templates[key]
    if isinstance(template, str) and not template.strip():
        raise StepError(f"{setting} 設為 {key}，但 core/prompts.py 中的對應模板還沒填寫")
    return template


# ============================================================
#  擷取（性價比模型）
# ============================================================

_EXTRACT_SYSTEM = """\
你負責從小說中整理資料。
只寫小說裡有的內容，不要編造。沒有資訊的欄位留空，不要寫「未提及」「沒有描寫」。
名稱照抄原文。"""


def _extract_system(text: str) -> str:
    """同一段小說的每次擷取都會得到相同的 system，不影響前綴快取。"""
    return _system(f"{_EXTRACT_SYSTEM}\n{language_rule(text).removeprefix('- ')}。")

_CHARACTER_RULES = """\
角色（characters）：
- 同一個人只寫一筆，其他稱呼放進 aliases
- name 寫本名。沒有本名才寫稱謂
- 主角自稱「我」時，name 寫主角的姓名；不知道姓名就寫「敘事者」
- 身體互換或變身時，靈魂是誰就算誰，並在 appearance 寫明現在的身體
- 被催眠、附身、失憶或偽裝時的表現不是本性，不要寫進 personality。寫進 moments 和 quotes 時要註明，例如「（被催眠時）」
- aliases 不要寫「他」「哥哥」「師父」「老闆」這種誰都能用的稱呼
- moments 寫最能看出個性的片段，要有具體的動作或反應，不要只寫心情"""

_WORLD_RULES = """\
世界觀（world_entries）：
- 只寫之後還會用到的設定，不寫日常場景，也不寫人物
- type 只能是：location（地點）、event（重大事件）、faction（組織、種族）、rule（能力體系、規則）、item（重要物品）、other（其他）
- keywords 要獨特，不要寫「城」「劍」這種到處都有的詞"""

# 每種詳細程度的（角色範圍, 世界觀範圍）
_EXTRACT_SCOPE = {
    "minimal": (
        "只寫主要角色。每個欄位一句話，moments 和 quotes 各寫 1 個",
        "只寫最核心的設定。content 寫 1～2 句",
    ),
    "standard": (
        "寫所有有名字、有台詞或行動的角色。"
        "主要角色寫詳細，moments 和 quotes 各寫 2～4 個；配角簡單寫",
        "寫重要的設定。content 寫 2～4 句",
    ),
    "detailed": (
        "寫所有有名字的角色，包含配角。保留細節，moments 和 quotes 各寫 3～5 個",
        "寫所有設定，保留細節",
    ),
    "single": (
        "這是完整的小說，寫所有有名字的角色，並寫出角色從開頭到結尾的變化。"
        "主要角色越詳細越好，moments 和 quotes 各寫 6～8 個；配角簡單寫",
        "這是完整的小說，寫所有設定，越詳細越好。同一個設定只寫一筆",
    ),
    "custom_1": EXTRACT_CUSTOM_1,
    "custom_2": EXTRACT_CUSTOM_2,
}

_CHARACTER_SCHEMA = """\
  "characters": [
    {
      "name": "本名",
      "aliases": ["綽號", "稱號"],
      "appearance": "外貌、服裝、神態、小動作",
      "personality": "是什麼樣的人，在意什麼、討厭什麼，對不同人的態度有什麼不同",
      "moments": ["發生什麼事 → 這個角色怎麼做、怎麼說"],
      "speech_pattern": "語氣、口頭禪、怎麼稱呼自己和別人",
      "quotes": ["（對誰、在什麼情況下說）原文台詞，一字不改"],
      "relationships": "和誰是什麼關係、怎麼看待對方",
      "background": "身份、能力、經歷、目標"
    }
  ]"""

_WORLD_SCHEMA = """\
  "world_entries": [
    {
      "type": "location",
      "name": "原文中的名稱",
      "keywords": ["名稱", "簡稱"],
      "content": "說明這是什麼、有什麼作用"
    }
  ]"""


_CHANGES_SCHEMA = """\
{
  "characters": [
    {
      "name": "本名",
      "changes": ["中毒 → 雙眼失明", "解毒 → 恢復視力，但開始怕黑", "被對方所救 → 從懷疑變成信任"]
    }
  ]
}"""


_MOTIVES_SCHEMA = """\
{
  "characters": [
    {
      "name": "本名",
      "motives": [
        {"action": "做了什麼", "reason": "為什麼這樣做", "basis": "原文寫明"}
      ]
    }
  ]
}"""

# 動機的依據。分開記，才不會把嘴上的理由或模型的猜測當成事實
MOTIVE_BASES = ("原文寫明", "角色自己說的", "從行動推測", "未說明")


def _strings(value) -> set[str]:
    if isinstance(value, dict):
        return set().union(*(_strings(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_strings(v) for v in value))
    return {value}


# 範例裡的說明文字。較弱的模型可能原樣抄回來，擷取後要濾掉
EXTRACT_PLACEHOLDERS = _strings(
    json.loads("{" + _CHARACTER_SCHEMA + "," + _WORLD_SCHEMA + "}")
) | _strings(json.loads(_CHANGES_SCHEMA)) | {"做了什麼", "為什麼這樣做"}


def build_extract_messages(targets: tuple[str, ...], text: str) -> list[dict]:
    """
    擷取用 prompt。targets 為 ("characters",)、("world_entries",) 或兩者皆有，
    只會要求模型輸出指定的部分。
    """
    scope = _select("extract_template", "standard", _EXTRACT_SCOPE)
    is_custom = isinstance(scope, str)

    rules, schemas = [], []
    for target, index, base_rules, schema in (
        ("characters",    0, _CHARACTER_RULES, _CHARACTER_SCHEMA),
        ("world_entries", 1, _WORLD_RULES,     _WORLD_SCHEMA),
    ):
        if target not in targets:
            continue
        schemas.append(schema)
        if not is_custom:
            rules.append(f"{base_rules}\n- {scope[index]}")
    if is_custom:
        rules.append(scope.strip())

    names = "角色與世界觀" if len(schemas) == 2 else (
        "角色" if "characters" in targets else "世界觀"
    )
    user = (
        f"<小說>\n{text}\n</小說>\n\n"
        f"請整理以上小說中的{names}資料。\n\n"
        + "\n\n".join(rules)
        + f"\n\n{_JSON_RULES}沒有內容時填 []。\n\n"
        "格式：\n{\n" + ",\n".join(schemas) + "\n}"
    )
    return _messages(_extract_system(text), user)


def _group_listing(groups: list[list[str]]) -> str:
    return "\n".join(
        f"- {names[0]}" + (f"（也叫：{'、'.join(names[1:])}）" if names[1:] else "")
        for names in groups
    )


def build_changes_messages(groups: list[list[str]], text: str) -> list[dict]:
    """
    只擷取角色的變化。groups 為空時由模型自行挑選主要角色。
    system 與小說部分同樣必須和其他擷取請求完全相同，才能命中前綴快取。
    """
    if groups:
        task = f"請找出以上小說中，這些角色發生了什麼變化，其他人都不要寫：\n{_group_listing(groups)}"
        name_rule = "name 照上面列出的寫"
    else:
        task = "請找出以上小說中，主要角色發生了什麼變化。"
        name_rule = "name 寫本名。主角自稱「我」時，寫主角的姓名；不知道姓名就寫「敘事者」"
    user = (
        f"<小說>\n{text}\n</小說>\n\n"
        f"{task}\n\n"
        "變化（changes）：\n"
        f"- {name_rule}\n"
        "- 只寫會影響角色之後的變化，分成這幾種：身體、記憶、能力、身份、和某人的關係、對事情的看法、被控制或偽裝\n"
        "- 開始和結束都要寫。例如受傷和痊癒、被催眠和催眠解除，各寫一句\n"
        "- 動作、對話、習慣、日常小事不是變化，不要寫。每人最多 5 句，只挑最重要的\n"
        "- 依發生的先後排列，每句 40 字以內\n\n"
        f"{_JSON_RULES}沒有內容時填 []。\n\n"
        f"格式：\n{_CHANGES_SCHEMA}"
    )
    return _messages(_extract_system(text), user)


def build_motives_messages(groups: list[list[str]], text: str) -> list[dict]:
    """只擷取角色這樣做的原因。前綴同樣必須和其他擷取請求完全相同。"""
    if groups:
        task = f"請找出以上小說中，這些角色為什麼這樣做，其他人都不要寫：\n{_group_listing(groups)}"
        name_rule = "name 照上面列出的寫"
    else:
        task = "請找出以上小說中，主要角色為什麼這樣做。"
        name_rule = "name 寫本名。主角自稱「我」時，寫主角的姓名；不知道姓名就寫「敘事者」"
    user = (
        f"<小說>\n{text}\n</小說>\n\n"
        f"{task}\n\n"
        "動機（motives）：\n"
        f"- {name_rule}\n"
        "- action 挑最能看出這個人的選擇，優先挑：說的和做的不一樣、對自己沒好處還是做、不肯做某件事、對某個人特別不同\n"
        "- reason 寫這個人自己的具體原因，要連到他經歷過的事、在意的人或害怕的事。不要寫「善良」「責任感」「嘴硬心軟」這種標籤\n"
        "- basis 只能填這四種：\n"
        "  原文寫明：敘述直接寫出原因\n"
        "  角色自己說的：只是他嘴上的理由，不一定是真的\n"
        "  從行動推測：沒有明說，但前後的言行有線索。reason 要寫出是什麼線索\n"
        "  未說明：這個行為很反常，前後又找不到任何線索，才用這個。不要自己編原因\n"
        "- 被催眠、附身或控制時做的事不是他的選擇，不要寫\n"
        "- 每人最多 5 筆，每筆 60 字以內。普通的動作、問話、任何人都會做的事不用寫\n\n"
        f"{_JSON_RULES}沒有內容時填 []。\n\n"
        f"格式：\n{_MOTIVES_SCHEMA}"
    )
    return _messages(_extract_system(text), user)


def build_focus_messages(groups: list[list[str]], text: str) -> list[dict]:
    """
    針對指定角色再仔細擷取一次。groups 為 [[主名, 其他名稱...], ...]。

    system 與小說部分必須和 build_extract_messages 完全相同，
    這樣緊接在第一次擷取之後送出時，小說部分可以命中 API 的前綴快取。
    """
    listing = _group_listing(groups)
    user = (
        f"<小說>\n{text}\n</小說>\n\n"
        f"請仔細整理以上小說中的這些角色，其他人都不要寫：\n{listing}\n\n"
        "角色（characters）：\n"
        "- 每人只寫一筆，name 照上面列出的寫，沒有出場的不用寫\n"
        "- 身體互換或變身時，靈魂是誰就算誰，並在 appearance 寫明現在的身體\n"
        "- 被催眠、附身、失憶或偽裝時的表現不是本性，不要寫進 personality。寫進 moments 和 quotes 時要註明，例如「（被催眠時）」\n"
        "- 越詳細越好，小習慣、小動作、情緒變化都要寫\n"
        "- moments 寫 4～8 個最能看出個性的片段，要有具體的動作或反應，不要只寫心情\n"
        "- quotes 寫 4～8 句，選語氣和情緒不同的台詞\n\n"
        f"{_JSON_RULES}沒有內容時填 []。\n\n"
        "格式：\n{\n" + _CHARACTER_SCHEMA + "\n}"
    )
    return _messages(_extract_system(text), user)


# ============================================================
#  別名判斷
# ============================================================

_ALIAS_SYSTEM = "你負責找出小說角色清單中，哪些名字其實是同一個人。"

_ALIAS_TASK = """\
請把同一個人的 name 歸為一組：
- 看 aliases 和 identity 判斷。一方的 aliases 出現另一方的 name，通常是同一人
- 親屬、同姓、身體互換的兩個人是不同的人，不要合併
- 不確定就不要合併
- 只能用清單裡的 name，每個 name 都要出現，而且只出現一次
- canonical 寫這個人的本名，aliases 寫同組其他的 name，沒有就填 []"""


_GROUP_FORMAT = """\
格式：
[
  {"canonical": "主要名稱", "aliases": ["同組的其他 name"]},
  {"canonical": "沒有同義名稱的", "aliases": []}
]"""


def build_alias_messages(profiles: list[dict]) -> list[dict]:
    """profiles：[{"name", "aliases", "identity"}, ...]"""
    listing = "\n".join(json.dumps(p, ensure_ascii=False) for p in profiles)
    user = (
        f"<角色清單>\n{listing}\n</角色清單>\n\n"
        f"{_ALIAS_TASK}\n\n{_JSON_RULES}\n\n"
        f"{_GROUP_FORMAT}"
    )
    return _messages(_system(_ALIAS_SYSTEM), user)


_WORLD_MERGE_TASK = """\
請把指向同一個東西的 name 歸為一組：
- 全名、簡稱、別稱算同一個，例如「天京城」和「天京」
- 一個包含另一個，不算同一個，例如「天京城」和「天京城的皇宮」
- 不同時間發生的事件，不算同一個
- 不確定就不要合併
- 只能用清單裡的 name，每個 name 都要出現，而且只出現一次
- canonical 寫最完整的名稱，aliases 寫同組其他的 name，沒有就填 []"""


def build_world_merge_messages(profiles: list[dict]) -> list[dict]:
    """profiles：[{"name", "keywords", "content"}, ...]，應為同一類型的條目"""
    listing = "\n".join(json.dumps(p, ensure_ascii=False) for p in profiles)
    user = (
        f"<設定清單>\n{listing}\n</設定清單>\n\n"
        f"{_WORLD_MERGE_TASK}\n\n{_JSON_RULES}\n\n{_GROUP_FORMAT}"
    )
    return _messages(
        _system("你負責找出小說設定清單中，哪些名稱其實是同一個東西。"), user
    )


# ============================================================
#  角色卡生成（高性能模型）
# ============================================================

_CARD_SYSTEM = """\
你負責把小說角色的資料寫成 SillyTavern 角色卡。
另一個 AI 會看著這張卡扮演這個角色，和使用者聊天。"""

_CARD_RULES = """\
- 用 {{char}} 代表角色，用 {{user}} 代表使用者
- 身份、關係、能力、經歷只能用資料裡有的，不要編造
- 資料依故事先後排列，前後不同時以後面的為準
- 性格要從「具體片段」看出來，並把最有代表性的反應寫進 personality，少用空泛的形容詞
- {{user}} 是新登場的陌生人，不是資料裡的任何角色。不要設定 {{user}} 的身份、外貌、傷勢，不要寫 {{user}} 的動作，也不要用角色對別人的專屬稱呼叫他
- 不要提到「小說」「原文」「資料」，沒有的資訊直接略過，不要寫「未描述」"""

# 有「狀態變化」資料時才附上
_CHANGES_RULES = """\
- 外貌、性格、能力寫「狀態變化」最後的樣子
- 重要的轉變寫進 description，說明原因和留下的影響
- 已經解除的催眠、附身、失憶、偽裝只當成經歷寫進 description。personality 只寫現在的樣子，不要寫被控制時的言行
- 還沒解除的，原本的樣子和現在的表現都要寫"""

# 有「動機」資料時才附上
_MOTIVES_RULES = """\
- 多寫一個欄位 motivation，寫 3～6 條，每條 80 字以內，照「因為…，所以…」的方式寫
- 「因為」後面寫他經歷過的事、害怕的事、想要的東西、在意的人，要具體
- 「所以」後面寫他現在會怎麼做，尤其是看起來矛盾、或別人勸也不會改的事
- 不同段落要互相對照。同一個人、物品、數字在別的段落出現過，常常就是原因
- 「角色自己說的」只是嘴上的理由。和真正的原因不同時，寫成「嘴上說…」
- 對照不出原因的事不要寫進 motivation，不要編
- 不要用「善良」「嘴硬心軟」「責任感」這種標籤，也不要只是重述劇情"""

# 由程式接在 motivation 後面，一起放進 personality。模型知道動機後，容易讓角色一開口就剖析自己
MOTIVES_NOTE = {
    "traditional": "以上是 {{char}} 的內心，要從行動看出來。{{char}} 不會主動說明，被問到也不一定會承認。",
    "simplified":  "以上是 {{char}} 的内心，要从行动看出来。{{char}} 不会主动说明，被问到也不一定会承认。",
}

# 開場白長度，主要開場白與替代開場白共用
_GREETING_LENGTH = {"default": "150～300 字", "immersive": "300～500 字", "concise": "60～120 字"}

# 模型容易寫得太短，因此明確寫出「至少」
_CARD_STYLES = {
    "default": """\
- description 至少 400 字，最多 700 字
- personality 至少 250 字，最多 450 字，一行寫一項
- mes_example 寫 2 段，{{char}} 每次回應約 80～150 字""",
    "immersive": """\
- description 至少 600 字，最多 1000 字，寫得有畫面感
- personality 至少 400 字，最多 700 字，寫出角色矛盾的一面
- mes_example 寫 5 段，{{char}} 每次回應約 150～250 字""",
    "concise": """\
- description 約 120～200 字
- personality 約 60～100 字，寫 3～5 個特質
- mes_example 寫 2 段，{{char}} 每次回應約 40～80 字""",
    "custom_1": CARD_CUSTOM_1,
    "custom_2": CARD_CUSTOM_2,
}

_CARD_SCHEMA = """\
{
  "name": "角色名稱",
  "description": "身份、外貌、經歷、能力、人際關係",
  "personality": "性格、弱點、對不同人的態度、說話習慣",
  "scenario": "{{char}} 和 {{user}} 在什麼情況下相遇，約 100 字",
  "first_mes": "開場白",
  "mes_example": "<START>\\n{{user}}: 使用者的話\\n{{char}}: 角色的動作和台詞\\n<START>\\n{{user}}: 另一個情境的話\\n{{char}}: 以台詞為主的回應",
  "creator_notes": "給使用者的一句建議",
  "tags": ["性別", "性格", "身份"]
}"""

# 開場白風格：設定鍵 → 給模型的說明。設定中填其他文字則直接當作說明使用
GREETING_STYLES = {
    "scene":    "第一句就寫角色正在做的事，順帶交代場景，再讓角色開口",
    "dialogue": "以角色的台詞為主，動作描寫只用一兩句帶過",
    "daily":    "輕鬆的日常場景，角色正在做平常會做的事",
    "conflict": "從緊張或衝突的場面開始，一開頭就有事發生",
    "warm":     "安靜溫柔的場面，角色流露出平時少見的一面",
    "monologue": "用角色的第一人稱「我」來敘述，寫出內心想法",
}

_GREETING_RULES = """\
- 只挑一兩個最能表現角色的動作，不要把手上的動作一個接一個列出來
- 結尾不要用「是要…，還是要…？」這種選擇題
- 不要用天氣或風景開頭
- 場景和動作直接敘述，台詞用「」
- 只寫 {{char}} 的言行，不要替 {{user}} 說話或行動
- 結尾停在動作或台詞，讓 {{user}} 有話可接，不要感慨或總結"""


_EXAMPLE_RULES = """\
- 每一段都用 <START> 開頭，各段的情境和情緒要不同
- {{user}} 只說一兩句，{{char}} 的台詞用「」
- 第一段動作和台詞並重，第二段以台詞為主，之後輪流。以台詞為主的可以短一點，不要硬湊描寫
- 寫 {{char}} 和 {{user}} 之間的新對話，不要重演資料裡發生過的事
- {{char}} 的用詞、句子長短、口頭禪要和「原文台詞」一樣"""


def greeting_styles() -> list[str]:
    """回傳要生成的開場白風格說明。第一個是主要開場白，其餘是替代開場白。"""
    styles = get("greeting_styles") or ["scene"]
    if isinstance(styles, str):
        styles = [styles]
    styles = [str(s).strip() for s in styles if s and str(s).strip()]
    return [GREETING_STYLES.get(s, s) for s in styles] or [GREETING_STYLES["scene"]]


# 角色資料少於這個字數時，不要求最低字數，否則模型會自己編設定來湊
_SPARSE_SUMMARY = 1200


def _greeting_length() -> str:
    length = _GREETING_LENGTH.get(get("card_template", "default"))
    return f"- 長度 {length}，用行動和台詞表現角色此刻在意什麼\n" if length else ""


# 草稿模式：附在開場白的要求後面，由 core/polish.py 取出定稿。
# 以整則開場白為單位；再切細會變成好幾個不相干的小場景。
_DRAFT_FORMAT = """\
先寫草稿，再分析，最後寫定稿。草稿和分析要放在 <!-- --> 裡，定稿不要。

範例：
<!-- 草稿：她不是生氣，而是失望——他又遲到了。「坐吧。」她的聲音很輕。 -->
<!-- 分析之：「不是生氣，而是失望」是禁用句式，也在解釋心情，刪掉，改寫看得見的東西。破折號刪掉。「聲音很輕」形容聲音，刪掉。 -->
桌上的麵已經涼了。她把筷子推到他面前。「坐吧。」

- 整則開場白一起處理，只寫一份草稿、一份分析、一份定稿
- 分析時要引用草稿裡違反規則、或最像套話的地方，說明怎麼改
- 定稿不能只刪不補，刪掉套話後補上具體的內容

輸出格式：
<!-- 草稿：整則開場白的草稿 -->
<!-- 分析之：… -->
整則開場白的定稿{length}"""


def _draft_format() -> str:
    length = _GREETING_LENGTH.get(get("card_template", "default"))
    return _DRAFT_FORMAT.replace("{length}", f"（{length}）" if length else "")


def build_polish_messages(texts: list[str], issues: list) -> list[dict]:
    """issues：core.polish.Issue 的清單。模型只需要回傳改寫後的句子。"""
    listing = "\n".join(
        f"{i}. {issue.sentence}\n   問題：{'；'.join(issue.reasons)}" for i, issue in enumerate(issues, 1)
    )
    user = (
        "<文章>\n" + "\n\n---\n\n".join(texts) + "\n</文章>\n\n"
        f"下面這些句子需要改寫：\n\n{listing}\n\n"
        "規則：\n"
        "- 只改有問題的寫法，意思不變，要能和前後文接上\n"
        "- 可以直接刪掉有問題的部分，不要換成另一種套話\n"
        "- 台詞的「」、{{user}}、{{char}} 要保留\n"
        f"{language_rule(''.join(texts))}\n\n"
        "一行寫一句，只輸出編號和改寫後的句子，例如：\n1. 改寫後的句子"
    )
    return _messages(_system("你負責修改文章裡的句子。"), user)


def build_card_messages(
    character_name: str, summary: str, has_changes: bool = False, source: str = "",
    has_motives: bool = False,
) -> list[dict]:
    """source：不含繁體欄位標題的原始資料，用來判斷字形"""
    changes = f"角色的變化：\n{_CHANGES_RULES}\n\n" if has_changes else ""
    schema = _CARD_SCHEMA
    if has_motives:
        schema = schema.replace(
            '  "scenario"', '  "motivation": ["因為小時候挨過餓，所以看到食物被浪費就會發火，嘴上只說是小氣"],\n  "scenario"')
    motives = f"角色的動機：\n{_MOTIVES_RULES}\n\n" if has_motives else ""
    style = _select("card_template", "default", _CARD_STYLES).strip()
    if len(summary) < _SPARSE_SUMMARY:
        style = re.sub(r"至少 \d+ 字，最多", "最多", style)
        style += "\n- 這個角色的資料很少，description 和 personality 有多少寫多少，寫短沒關係"
    user = (
        f"<角色資料>\n{summary}\n</角色資料>\n\n"
        f"請為「{character_name}」製作角色卡。\n\n"
        f"規則：\n{_CARD_RULES}\n{language_rule(source or summary)}\n\n"
        f"{changes}{motives}"
        f"篇幅：\n{style}\n\n"
        f"開場白 first_mes：\n- 風格：{greeting_styles()[0]}\n{_greeting_length()}{_GREETING_RULES}\n\n"
        f"對話範例 mes_example：\n{_EXAMPLE_RULES}\n\n"
        f"開場白和對話範例的文筆：\n{WRITING_RULES.strip()}\n\n"
        f"{_JSON_RULES}\n\n"
        f"格式：\n{schema}"
    )
    return _messages(_system(_CARD_SYSTEM), user)


def build_greeting_messages(card: dict, style: str, existing: list[str]) -> list[dict]:
    """
    依已完成的角色卡再寫一則開場白。
    每則單獨請求、直接輸出純文字，避免要求模型一次在 JSON 裡寫好幾篇長文。
    """
    output = _draft_format() if get("draft_review", False) else "只輸出開場白本身，不要加標題或說明。"
    others = "請為 {{char}} 寫一則開場白。\n\n"
    if existing:
        others = (
            "<已有的開場白>\n" + "\n\n---\n\n".join(existing) + "\n</已有的開場白>\n\n"
            "請為 {{char}} 再寫一則開場白。"
            "地點、正在做的事、開頭和結尾的寫法都要和已有的不同。\n\n"
        )
    user = (
        f"<角色卡>\n名稱：{card['name']}\n\n{card['description']}\n\n"
        f"{card['personality']}\n\n對話範例：\n{card['mes_example']}\n</角色卡>\n\n"
        f"{others}"
        f"- 風格：{style}\n{_greeting_length()}{_GREETING_RULES}\n"
        f"{WRITING_RULES.strip()}\n"
        "- 用 {{char}} 代表角色，用 {{user}} 代表使用者\n"
        "- {{user}} 是新登場的陌生人，不是故事裡的任何角色。不要設定 {{user}} 的身份、外貌、傷勢，也不要用角色對別人的專屬稱呼叫他\n"
        f"{language_rule(card['description'] + card['personality'])}\n\n"
        f"{output}"
    )
    return _messages(_system("你負責為角色扮演撰寫開場白。"), user)


# ============================================================
#  世界書生成（高性能模型）
# ============================================================

_WORLDBOOK_SYSTEM = """\
你負責把小說的設定寫成 SillyTavern 世界書條目。
聊天中出現關鍵字時，AI 就會看到這個條目的 content。"""

_WORLDBOOK_RULES = """\
- 只用資料裡有的內容，不要編造。資料少就寫短一點
- content 開頭先寫出名稱，並說明它是什麼
- keywords 寫 3～6 個聊天時會打出來的詞，包含名稱和簡稱，不要寫「城」「劍」這種太常見的詞
- 不要提到「小說」「原文」「資料」"""

# 不同類型應該寫清楚的重點
_WORLDBOOK_FOCUS = {
    "location": "位置、外觀與氛圍、用途、由誰掌控、進出限制或危險",
    "event":    "起因、經過、參與者、結果，以及對現況的影響",
    "faction":  "性質與目的、結構、重要成員、立場、與其他勢力的關係",
    "rule":     "運作方式、條件、限制、代價或違反的後果",
    "item":     "外觀、功能、限制、來歷、目前的持有者",
    "other":    "它是什麼、為何重要、如何影響角色的行動",
}

_WORLDBOOK_STYLES = {
    "narrative":     "content 約 100～250 字，寫成通順的段落，語氣符合故事的氛圍",
    "informational": "content 約 80～200 字，一行寫一項資訊，簡潔客觀",
    "custom_1": WORLDBOOK_CUSTOM_1,
}


def build_worldbook_messages(entry: dict) -> list[dict]:
    """entry：{"type", "name", "keywords", "raw_contents"}"""
    style    = _select("worldbook_template", "narrative", _WORLDBOOK_STYLES).strip()
    focus    = _WORLDBOOK_FOCUS.get(entry["type"], _WORLDBOOK_FOCUS["other"])
    keywords = "、".join(entry["keywords"]) or "（無）"
    contents = "\n\n".join(entry["raw_contents"])
    user = (
        "<設定資料>\n"
        f"名稱：{entry['name']}\n"
        f"類型：{entry['type']}\n"
        f"原始關鍵字：{keywords}\n\n"
        f"{contents}\n"
        "</設定資料>\n\n"
        f"請為「{entry['name']}」製作世界書條目。\n\n"
        f"規則：\n{_WORLDBOOK_RULES}\n{language_rule(contents)}\n"
        f"- 重點寫：{focus}。資料裡沒有的就跳過\n"
        f"- {style}\n\n"
        f"{_JSON_RULES}\n\n"
        '格式：\n{\n  "name": "名稱",\n  "keywords": ["名稱", "簡稱"],\n'
        '  "content": "條目內容",\n  "comment": "一句話備註，給人看的"\n}'
    )
    return _messages(_system(_WORLDBOOK_SYSTEM), user)


# ============================================================
#  JSON 修復
# ============================================================

def build_repair_messages(raw: str) -> list[dict]:
    return _messages(
        "你負責修復格式損壞的 JSON。",
        f"<損壞的JSON>\n{raw}\n</損壞的JSON>\n\n"
        "請修正 JSON 的語法錯誤。只修語法，不要增加、刪除或改寫內容。\n"
        f"{_JSON_RULES}",
    )
