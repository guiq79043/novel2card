# core/language.py
# 繁體／簡體判斷：指定輸出字形，並找出混進另一種字形的輸出

# 繁簡寫法不同的常用字，同一位置互相對應。
# 不收「後/后」「裡/里」這類在另一種字形裡也會正常出現的字。
_TRADITIONAL = (
    "這個們來說對時會過還開關門見問話頭東車長風馬書學國點樣聽讓從邊兒氣臉"
    "沒為與無當經實現發動麼給應該認識誰語請謝讀寫紅綠藍黃銀錢鐵劍傷殺斷麵"
    "爾愛歡樂單雙飛鳥魚龍歲歷傳報場塊壓墻張強彎幾萬滿燈煙熱淚濕濃靜聲觸訴"
)
_SIMPLIFIED = (
    "这个们来说对时会过还开关门见问话头东车长风马书学国点样听让从边儿气脸"
    "没为与无当经实现发动么给应该认识谁语请谢读写红绿蓝黄银钱铁剑伤杀断面"
    "尔爱欢乐单双飞鸟鱼龙岁历传报场块压墙张强弯几万满灯烟热泪湿浓静声触诉"
)
# 兩種字形寫法相同，或在繁體裡也常用的字，不能拿來判斷
_AMBIGUOUS = set("面几与强")
_PAIRS = [
    (t, s) for t, s in zip(_TRADITIONAL, _SIMPLIFIED, strict=True)
    if t != s and s not in _AMBIGUOUS
]
_ONLY = {
    "traditional": {t for t, _ in _PAIRS},
    "simplified":  {s for _, s in _PAIRS},
}


def script_of(text: str) -> str | None:
    """回傳 "traditional"、"simplified"，無法明確判斷時回傳 None。"""
    traditional = sum(c in _ONLY["traditional"] for c in text)
    simplified  = sum(c in _ONLY["simplified"] for c in text)
    if traditional > simplified * 3:
        return "traditional"
    if simplified > traditional * 3:
        return "simplified"
    return None


def language_rule(text: str) -> str:
    """
    由程式判斷字形並直接寫明，因為較弱的模型看到
    「和資料相同的字形」時，仍可能中途換成另一種。
    """
    return {
        "traditional": "- 全部使用繁體中文",
        "simplified":  "- 全部使用简体中文",
    }.get(script_of(text), "- 使用和資料相同的語言與字形")


def count_mixed(output: str, source: str) -> int:
    """輸出裡有幾個字用了和 source 不同的字形。source 本身出現過的字不算。"""
    script = script_of(source)
    if script is None:
        return 0
    wrong = _ONLY["simplified" if script == "traditional" else "traditional"] - set(source)
    return sum(c in wrong for c in output)
