# core/polish.py
# 開場白與對話範例的文筆處理：取出草稿模式的定稿、找出口癖句子、套用改寫

import re
from typing import NamedTuple

# ============================================================
#  草稿模式：<!-- 草稿 --> <!-- 分析 --> 定稿
# ============================================================

def _plain(text: str) -> str:
    """只留文字，用來比對兩段內容是否相同。"""
    return re.sub(r"\{\{\w+\}\}|[\W_]", "", text)


def strip_drafts(text: str) -> str | None:
    """
    移除草稿與分析，只留下定稿。
    註解沒有成對時無法分辨哪些是定稿，回傳 None，由呼叫端重做。
    """
    # 有時會把定稿也包進註解
    text = re.sub(r"<!--\s*定稿[：:]\s*(.*?)-->", r"\1", text, flags=re.DOTALL)
    parts = re.split(r"<!--(.*?)-->", text, flags=re.DOTALL)
    # parts：[正文, 註解, 正文, 註解, …, 正文]
    if any("<!--" in p or "-->" in p for p in parts[::2]):
        return None
    # 較弱的模型會先寫一次正文，再把同一段當成草稿。那一次不是定稿，要去掉
    for i in range(1, len(parts), 2):
        draft = _plain(re.sub(r"^\s*草稿[：:]", "", parts[i]))
        blocks = re.split(r"\n\s*\n", parts[i - 1])
        while blocks and (not _plain(blocks[-1]) or (draft and draft in _plain(blocks[-1]))):
            blocks.pop()
        parts[i - 1] = "\n\n".join(b.strip() for b in blocks if b.strip())
    final = "\n\n".join(p.strip() for p in parts[::2] if p.strip())
    final = re.sub(r"^\s*(?:整則)?(?:開場白)?的?定稿(?:（[^）]*）)?[：:]\s*", "", final, flags=re.MULTILINE).strip()
    return final or None


# ============================================================
#  找出口癖
# ============================================================

class Issue(NamedTuple):
    sentence: str
    reasons: tuple[str, ...]


# (給模型看的說明, 樣式)。繁體與簡體小說都要能比對
_TICS = [(reason, re.compile(pattern)) for reason, pattern in (
    ("用了「不是…而是…」的句式", r"不是[^。！？「」]{1,25}(?:而是|，是)"),
    ("用了破折號",               r"—|──"),
    ("用了「不…不…」的句式",     r"不([^，。不\s])[^，。不\s]?不(?!\1)[^，。不\s]"),
    ("用了「沒…，只…」的句式",   r"[沒没][^。，！？「」]{1,12}，(?:只是?|就)[^有能]"),
    ("形容了聲音或語氣",         r"(?:[聲声]音|[語语][氣气]|嗓音|[聲声][線线])[^，。「]{0,6}(?:[輕轻]|低|[啞哑]|淡|平|冷|柔|[聽听]不出)"),
    ("用了拖節奏的動作",         r"[頭头]也[不沒没]抬|[沒没]有?抬[頭头]|抬[眼眸]|[頓顿]了[頓顿]|停了[停一]|[過过]了(?:一?[會会]|片刻|半晌|很久|好久)|沉默了"),
    ("用了空泛的修飾詞",         r"[輕轻]{2}|微微|[緩缓]{2}|淡淡|彷[彿佛]|仿佛|一[絲丝]|一抹|似乎"),
    ("用了常見的身體套話",       r"嘴角|眼底|[轉转]了半圈|指[節节][^，。]{0,4}[發发]白"),
)]
_CHOICE_ENDING = re.compile(r"[還还]是[^。？！]{1,15}？」?$")
_BA_OPENING    = re.compile(r"^[^，。「]{0,8}把")

_SENTENCE = re.compile(r"[^。！？\n]*[。！？]+」?|[^。！？\n]+")


def _sentences(text: str) -> list[str]:
    result = []
    for line in text.split("\n"):
        if line.startswith("{{user}}:") or line.strip() == "<START>":
            continue
        line = line.removeprefix("{{char}}:")
        result += [s.strip() for s in _SENTENCE.findall(line) if s.strip()]
    return result


def _reasons(sentence: str) -> list[str]:
    return [reason for reason, pattern in _TICS if pattern.search(sentence)]


def find_issues(texts: list[str]) -> list[Issue]:
    """
    找出需要改寫的句子。texts 是同一張卡的所有開場白與對話範例。
    出現一次無妨、多則重複才顯得公式化的寫法，從第二次起才算問題。
    """
    found: dict[str, list[str]] = {}
    ba_openings = 0
    for text in texts:
        sentences = _sentences(text)
        for sentence in sentences:
            reasons = _reasons(sentence)
            if reasons:
                found.setdefault(sentence, []).extend(reasons)
        if not sentences or "<START>" in text:
            continue
        if _BA_OPENING.search(sentences[0]):
            ba_openings += 1
            if ba_openings > 1:
                found.setdefault(sentences[0], []).append("好幾則都用「某人把某物…」開頭，請換一種開頭")
        if _CHOICE_ENDING.search(sentences[-1]):
            found.setdefault(sentences[-1], []).append("結尾是「…還是…？」的選擇題")
    whole = "\n".join(texts)
    # 重複出現的句子無法確定要改哪一處
    return [Issue(s, tuple(dict.fromkeys(r))) for s, r in found.items() if whole.count(s) == 1]


# ============================================================
#  套用改寫
# ============================================================

def parse_rewrites(raw: str, count: int) -> dict[int, str]:
    """解析「1. 改寫後的句子」，回傳 {編號: 句子}。"""
    result = {}
    for match in re.finditer(r"^\s*(\d+)[.、．:：)]\s*(.+?)\s*$", raw, re.MULTILINE):
        number = int(match[1])
        if 1 <= number <= count:
            result.setdefault(number, match[2])
    return result


def _acceptable(old: str, new: str) -> bool:
    """改寫後問題要變少，而且沒有弄壞引號、佔位符或大幅增刪內容。"""
    return (
        new != old
        and len(_reasons(new)) < max(1, len(_reasons(old)))
        and all(new.count(m) == old.count(m) for m in ("「", "」", "{{user}}", "{{char}}"))
        and 0.3 * len(old) <= len(new) <= 1.6 * len(old) + 5
    )


def apply_rewrites(
    texts: list[str], issues: list[Issue], rewrites: dict[int, str],
) -> tuple[list[str], int]:
    """套用通過檢查的改寫，其餘保留原句。回傳 (新文字, 改了幾句)。"""
    texts, changed = list(texts), 0
    for number, issue in enumerate(issues, 1):
        new = rewrites.get(number, "")
        if not _acceptable(issue.sentence, new):
            continue
        texts = [t.replace(issue.sentence, new) for t in texts]
        changed += 1
    return texts, changed
