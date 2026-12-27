# pipeline/01_split_novel.py
# 小說分割模組
#
# 將原始小說文字依章節和字數上限切分成多個 chunk，
# 供後續擷取模組逐段處理。
#
# 輸出：
#   data/chunks/chunk_001.txt ... chunk_NNN.txt
#   data/chunks/mapping.json   ← 每個 chunk 包含的章節標題清單

import io
import re
import shutil
import time
from pathlib import Path

from core.config import get, load_config
from core.errors import StepError
from core.file_utils import (
    decode_novel, read_text, write_text, write_json,
    list_files, ensure_dirs,
)
import core.logger as log


# ============================================================
#  章節識別
# ============================================================

def create_chapter_pattern() -> re.Pattern:
    """建立支援多種章節格式的正則表達式（原始邏輯完整保留）"""
    patterns = [
        r'^第\d+章',
        r'^第[一二三四五六七八九十零〇壹貳參肆伍陸柒捌玖拾百千萬]+章',
        r'^第\d+回',
        r'^第[一二三四五六七八九十零〇壹貳參肆伍陸柒捌玖拾百千萬]+回',
        r'^章節\d+',
        r'^Chapter\s*\d+',
        r'^\d+\.',
        r'^[一二三四五六七八九十零〇壹貳參肆伍陸柒捌玖拾百千萬]+、',
        r'^\d+、',
    ]
    combined = '|'.join([f'({p})' for p in patterns])
    return re.compile(combined, re.IGNORECASE)


def make_chapter_checker(config: dict):
    """
    回傳 is_chapter_line(line) 函數。
    若 config 有自定義 chapter_regex 則同時檢查兩種模式。
    """
    chapter_pattern = create_chapter_pattern()
    custom_regex    = config.get("chapter_regex", "")

    if custom_regex:
        custom_pattern = re.compile(custom_regex)
        log.info(f"已載入自定義章節正則：{custom_regex}")
        def is_chapter_line(line: str) -> bool:
            return bool(chapter_pattern.match(line) or custom_pattern.match(line))
    else:
        def is_chapter_line(line: str) -> bool:
            return bool(chapter_pattern.match(line))

    return is_chapter_line


# ============================================================
#  chunk 儲存
# ============================================================

def save_chunk(
    text: str,
    chapter_titles: list[str],
    chunk_idx: int,
    chunks: dict[str, str],
    mapping: dict,
):
    """先收集在記憶體，確認是不是同一本小說之後才寫入磁碟。"""
    filename = f"chunk_{chunk_idx:03d}.txt"
    chunks[filename] = text
    mapping[filename] = chapter_titles


# ============================================================
#  換小說時封存舊資料
# ============================================================

# 屬於「目前這本小說」的所有輸出（設定鍵, 預設路徑）
_NOVEL_DATA = [
    ("chunk_output_dir",     "data/chunks"),
    ("char_response_dir",    "data/responses/characters"),
    ("char_raw_dir",         "data/raw_responses/characters"),
    ("char_bad_dir",         "data/bad_chunks/characters"),
    ("char_progress_file",   "data/progress_characters.json"),
    ("focus_response_dir",   "data/responses/focus"),
    ("focus_raw_dir",        "data/raw_responses/focus"),
    ("focus_bad_dir",        "data/bad_chunks/focus"),
    ("focus_progress_file",  "data/progress_focus.json"),
    ("changes_response_dir", "data/responses/changes"),
    ("changes_raw_dir",      "data/raw_responses/changes"),
    ("changes_bad_dir",      "data/bad_chunks/changes"),
    ("changes_progress_file", "data/progress_changes.json"),
    ("usage_file",           "data/usage.json"),
    ("wb_response_dir",      "data/responses/worldbook"),
    ("wb_raw_dir",           "data/raw_responses/worldbook"),
    ("wb_bad_dir",           "data/bad_chunks/worldbook"),
    ("wb_progress_file",     "data/progress_worldbook.json"),
    ("wb_gen_progress_file", "data/progress_worldbook_gen.json"),
    ("role_output_dir",      "data/roles_json"),
    ("minor_role_dir",       "data/roles_json_minor"),
    ("card_output_dir",      "data/cards"),
    ("draft_card_dir",       "data/cards_draft"),
    ("worldbook_output_dir", "data/worldbook"),
    ("trial_dir",            "data/trial"),
]


def is_same_novel(old_chunks: list[str], new_chunks: list[str]) -> bool:
    """
    判斷新舊 chunk 是否來自同一本小說。
    開頭相同（調整分段大小、連載更新）或有任何 chunk 相同（修改了部分內容）
    都算同一本，已完成的部分可以繼續沿用。
    """
    head_old = "".join("".join(old_chunks).split())[:500]
    head_new = "".join("".join(new_chunks).split())[:500]
    return head_old == head_new or bool(set(old_chunks) & set(new_chunks))


def archive_previous_novel() -> Path | None:
    """將上一本小說的所有輸出移到 data/archive/，避免混進新小說。"""
    target = Path(get("archive_dir", "data/archive")) / time.strftime("%Y%m%d_%H%M%S")
    moved = False
    for key, default in _NOVEL_DATA:
        source = Path(get(key, default))
        if not source.exists() or (source.is_dir() and not any(source.iterdir())):
            continue
        target.mkdir(parents=True, exist_ok=True)
        # 用設定鍵命名，避免不同路徑的同名資料夾互相覆蓋
        name = key.removesuffix("_dir").removesuffix("_file")
        shutil.move(str(source), str(target / (name + source.suffix)))
        moved = True
    return target if moved else None


# ============================================================
#  主流程
# ============================================================

def main():
    config    = load_config()
    input_file = Path(get("input_file", "a.txt"))
    output_dir = Path(get("chunk_output_dir", "data/chunks"))
    max_chars  = int(get("max_chunk_chars", 30000))
    mapping_file = Path(get("mapping_file", "data/chunks/mapping.json"))

    # 檢查輸入檔案
    if not input_file.is_file():
        raise StepError(f"找不到小說檔案：{input_file}")

    is_chapter_line = make_chapter_checker(config)

    # 讀取小說
    text, encoding = decode_novel(
        input_file.read_bytes(), get("input_encoding", "auto") or "auto"
    )
    if not text.strip():
        raise StepError(f"小說檔案是空的：{input_file}")
    log.info(f"小說編碼：{encoding}")
    broken = text.count("\ufffd")
    if broken:
        log.warning(
            f"有 {broken} 處無法解碼的字元，若內容是亂碼，"
            "請在 config.yaml 的 input_encoding 指定正確編碼"
        )
    lines = io.StringIO(text).readlines()

    log.section(f"小說分割開始｜來源：{input_file}｜上限：{max_chars} 字/段")

    # 分割演算法（原始邏輯完整保留）
    chunks: dict[str, str] = {}
    mapping       = {}
    current_chunk = ""
    current_titles: list[str] = []
    buffer_titles: list[str] = []   # 還在 buffer 裡、尚未確定屬於哪個 chunk 的標題
    chunk_count   = 1
    buffer        = ""

    for line in log.progress(lines, desc="掃描章節", unit="行"):
        line_stripped = line.strip()

        if line_stripped and is_chapter_line(line_stripped):
            if len(current_chunk) + len(buffer) > max_chars and current_chunk:
                save_chunk(current_chunk, current_titles, chunk_count, chunks, mapping)
                chunk_count   += 1
                current_chunk  = ""
                current_titles = []

            if buffer:
                current_chunk += buffer
                buffer         = ""

            current_titles += buffer_titles
            buffer_titles   = [line_stripped]

        buffer += line

        if len(current_chunk) + len(buffer) > max_chars:
            if current_chunk:
                save_chunk(current_chunk, current_titles, chunk_count, chunks, mapping)
                chunk_count   += 1
                current_chunk  = buffer
                current_titles = buffer_titles
            else:
                current_chunk  += buffer
                current_titles += buffer_titles
            buffer        = ""
            buffer_titles = []

    # 處理剩餘內容
    if buffer:
        current_chunk += buffer
        current_titles += buffer_titles
    if current_chunk.strip():
        save_chunk(current_chunk, current_titles, chunk_count, chunks, mapping)

    # 處理上一次的 chunk
    old_files = list_files(output_dir, "chunk_*.txt")
    if old_files:
        old_chunks = [read_text(f) for f in old_files]
        if is_same_novel(old_chunks, list(chunks.values())):
            for f in old_files:
                f.unlink()
        else:
            archived = archive_previous_novel()
            log.warning(f"偵測到換了一本小說，舊資料已移至 {archived}/")

    ensure_dirs(output_dir)
    for filename, chunk_text in chunks.items():
        write_text(output_dir / filename, chunk_text)

    # 儲存 mapping
    write_json(mapping_file, mapping)

    log.section("小說分割完成")
    log.success(f"共產生 {len(chunks)} 個 chunk → {output_dir}/")
    log.info(f"章節對應表已儲存至 {mapping_file}")


if __name__ == "__main__":
    main()
