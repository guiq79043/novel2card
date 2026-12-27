# core/file_utils.py
# 統一檔案讀寫工具

import hashlib
import json
import re
from pathlib import Path


# ---------- 基本讀寫 ----------

def read_text(path: str | Path, encoding: str = "utf-8") -> str:
    with open(path, "r", encoding=encoding) as f:
        return f.read()


# 中文小說最常見的字，用來判斷哪種編碼解出來的才是正常中文
_COMMON_CHARS = frozenset("的一是不了在人我他她有這这個个說说來来們们到道，。")


def decode_novel(raw: bytes, encoding: str = "auto") -> tuple[str, str]:
    """
    將小說檔案內容解碼，回傳 (文字, 使用的編碼)。

    auto：先試 UTF-8 / UTF-16（BOM），不行再比較 GB18030（含 GBK）與 Big5。
    GB18030 和 Big5 常常都能「成功」解碼，因此以常用字數量判斷哪個才對。
    無法解碼的零星位元組會變成 U+FFFD，由呼叫端決定是否警告。
    """
    if encoding and encoding.lower() != "auto":
        text, used = raw.decode(encoding, errors="replace"), encoding
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text, used = raw.decode("utf-16", errors="replace"), "utf-16"
    else:
        try:
            text, used = raw.decode("utf-8-sig"), "utf-8"
        except UnicodeDecodeError:
            candidates = [
                (raw.decode(enc, errors="replace"), enc)
                for enc in ("utf-8", "gb18030", "big5hkscs")
            ]
            text, used = max(
                candidates,
                key=lambda c: sum(ch in _COMMON_CHARS for ch in c[0]),
            )

    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    return text, used


def text_fingerprint(text: str) -> str:
    """內容指紋，用於判斷檔名相同但內容是否已改變。"""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def write_text(path: str | Path, content: str, encoding: str = "utf-8"):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding=encoding) as f:
        f.write(content)


def read_json(path: str | Path) -> any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: str | Path, data: any, indent: int = 2):
    """先寫到暫存檔再取代，程式被強制結束時不會留下寫到一半的檔案。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)
    temp.replace(path)


def append_to_json_list(path: str | Path, record: dict):
    """
    將 record 追加到一個 JSON 陣列檔案。
    若檔案不存在則建立；若已存在則讀取後追加。
    """
    path = Path(path)
    if path.exists():
        existing = read_json(path)
        if not isinstance(existing, list):
            existing = [existing]
        existing.append(record)
    else:
        existing = [record]
    write_json(path, existing)


# ---------- 檔名工具 ----------

def chunk_number(name) -> int:
    """「chunk_005」→ 5；沒有編號時回傳 0。"""
    match = re.search(r"\d+", str(name or ""))
    return int(match.group()) if match else 0



def safe_filename(name: str, max_len: int = 100) -> str:
    """
    轉換為安全的檔案名稱：
    - 移除 Windows 不允許的字符
    - 避開保留名稱（CON, PRN 等）
    - 限制長度
    """
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()

    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *[f"COM{i}" for i in range(1, 10)],
        *[f"LPT{i}" for i in range(1, 10)],
    }
    if safe.upper() in reserved:
        safe = f"角色_{safe}"

    if len(safe) > max_len:
        safe = safe[:max_len]

    return safe or "unnamed"


# ---------- 目錄管理 ----------

def ensure_dirs(*paths: str | Path):
    """確保多個目錄存在"""
    for p in paths:
        Path(p).mkdir(parents=True, exist_ok=True)


def list_files(directory: str | Path, pattern: str = "*.json") -> list[Path]:
    """列出目錄下符合 pattern 的檔案，依名稱排序"""
    return sorted(Path(directory).glob(pattern))
