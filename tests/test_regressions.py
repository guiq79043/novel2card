# 回歸測試：用本機假 API 伺服器跑真實流程，不需要網路或 API key。
#   python -m unittest discover tests

import importlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import yaml

import core.api_client as api
import core.config as config
import core.http_client as http_client
import core.parallel as parallel
import core.prompts as prompts
import core.polish as polish
import core.usage as usage
from core.errors import StepError
from core.file_utils import decode_novel, read_json

split      = importlib.import_module("pipeline.01_split_novel")
characters = importlib.import_module("pipeline.02a_extract_characters")
worldbook  = importlib.import_module("pipeline.02b_extract_worldbook")
combined   = importlib.import_module("pipeline.02_extract_combined")
merge      = importlib.import_module("pipeline.03_merge_roles")
cards      = importlib.import_module("pipeline.04_create_cards")
make_book  = importlib.import_module("pipeline.05_create_worldbook")


class FakeAPI(BaseHTTPRequestHandler):
    """reply(body) 回傳 (文字, finish_reason) 或 (HTTP 狀態碼, 錯誤訊息)"""
    reply = None
    requests: list = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeAPI.requests.append(body)
        first, second = FakeAPI.reply(body)
        if isinstance(first, int):
            data = json.dumps({"error": {"message": second}}).encode()
            self.send_response(first)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            for i in range(0, len(first), 50):
                self._event({"content": first[i:i + 50]}, None)
            self._event({}, second)
            if body.get("stream_options"):
                usage = {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
                         "choices": [], "usage": {
                             "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
                             "prompt_cache_hit_tokens": 90}}
                self.wfile.write(f"data: {json.dumps(usage)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
        except (BrokenPipeError, ConnectionResetError):
            pass  # 客戶端提前中斷

    def _event(self, delta, finish):
        chunk = {
            "id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())

    def log_message(self, *args):
        pass


def ok(data):
    return json.dumps(data, ensure_ascii=False), "stop"


def user_text(body):
    return body["messages"][-1]["content"]


class PipelineCase(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI)
        self.server.handle_error = lambda *_: None  # 客戶端中途切斷連線是正常情況
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.dir = tempfile.mkdtemp()
        self.old_cwd = os.getcwd()
        os.chdir(self.dir)
        shutil.copy(ROOT / "config.example.yaml", self.dir)
        FakeAPI.requests = []
        api._unsupported.clear()
        api._cooldown_until = 0.0
        http_client.reset_abort()
        self.sleep, api.time.sleep = api.time.sleep, lambda s: None
        base = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.configure(
            api_key="k", api_base=base, model="cheap",
            pro_api_key="k", pro_api_base=base, pro_model="pro",
            novel_title="測試", debug_mode=False,
        )

    def tearDown(self):
        api.time.sleep = self.sleep
        self.server.shutdown()
        self.server.server_close()
        os.chdir(self.old_cwd)
        shutil.rmtree(self.dir)

    def configure(self, **values):
        config.set_config_path("config.yaml")
        cfg = {**config.load_config(), **values}
        Path("config.yaml").write_text(yaml.dump(cfg, allow_unicode=True), encoding="utf-8")
        config.set_config_path("config.yaml")

    def call(self, **kw):
        return api.call_api(api.make_extract_client(), "cheap", [{"role": "user", "content": "hi"}], **kw)

    # ---------- API ----------

    def test_max_tokens_omitted_by_default_and_configurable(self):
        FakeAPI.reply = lambda b: ("好", "stop")
        self.assertEqual(self.call(max_tokens=config.max_tokens_for("extract")), "好")
        self.assertNotIn("max_tokens", FakeAPI.requests[-1])
        self.configure(extract_max_tokens=1234)
        self.call(max_tokens=config.max_tokens_for("extract"))
        self.assertEqual(FakeAPI.requests[-1]["max_tokens"], 1234)

    def test_truncated_output_is_rejected_without_retry(self):
        FakeAPI.reply = lambda b: ('{"characters": [', "length")
        self.assertIsNone(self.call())
        self.assertEqual(len(FakeAPI.requests), 1)

    def test_empty_output_is_retried(self):
        FakeAPI.reply = lambda b: ("", "stop") if len(FakeAPI.requests) == 1 else ("好", "stop")
        self.assertEqual(self.call(), "好")

    def test_looping_output_is_aborted(self):
        FakeAPI.reply = lambda b: ("正常開頭" + "我不知道我在說什麼。" * 5000, "stop")
        self.assertIsNone(self.call())
        long_text = "".join(f"第{i}句話都不一樣。" for i in range(3000))
        FakeAPI.reply = lambda b: (long_text, "stop")
        self.assertEqual(self.call(), long_text)

    def test_model_without_temperature_support(self):
        FakeAPI.reply = lambda b: (400, "temperature is not supported") if "temperature" in b else ("好", "stop")
        self.assertEqual(self.call(), "好")
        self.call()
        self.assertEqual(len(FakeAPI.requests), 3)  # 第二次呼叫不再試 temperature

    def test_thinking_can_be_disabled(self):
        FakeAPI.reply = lambda b: ("<think>x</think>好", "stop")
        self.assertEqual(self.call(), "好")
        self.assertNotIn("thinking", FakeAPI.requests[-1])
        self.assertEqual(self.call(thinking_mode=False), "好")
        self.assertEqual(FakeAPI.requests[-1]["thinking"], {"type": "disabled"})
        # 不認得這個參數的 API：自動拿掉
        FakeAPI.reply = lambda b: (400, "Unknown parameter: 'thinking'") if "thinking" in b else ("好", "stop")
        self.assertEqual(self.call(thinking_mode=False), "好")

    def test_mapping_lists_titles_of_each_chunk(self):
        self.split_into(4)
        self.assertEqual(read_json("data/chunks/mapping.json"),
                         {f"chunk_{i:03d}.txt": [f"第{i}章"] for i in range(1, 5)})

    def test_mixed_script_output_is_retried_once(self):
        source = "這是後來說的話，還沒開門"
        answers = iter(["这样不对", "這樣不對"])
        FakeAPI.reply = lambda b: (next(answers), "stop")
        self.assertEqual(self.call(source=source), "這樣不對")
        answers = iter(["這样不对", "这样不对"])  # 兩次都混用：選較少的，不無限重試
        self.assertEqual(self.call(source=source), "這样不对")
        FakeAPI.reply = lambda b: ("这样不对", "stop")
        before = len(FakeAPI.requests)
        self.call(source="这是后来说的话")   # 原文就是簡體
        self.call()                          # 沒有指定原文
        self.assertEqual(len(FakeAPI.requests) - before, 2)

    def test_api_without_usage_support(self):
        FakeAPI.reply = lambda b: (400, "unknown field stream_options") if "stream_options" in b else ("好", "stop")
        self.assertEqual(self.call(), "好")

    def test_usage_is_accumulated_per_step(self):
        self.configure(prices={"cheap": [2, 1, 10]})
        FakeAPI.reply = lambda b: ("好", "stop")
        with usage.step("甲"):
            self.call()
            with usage.step("乙"):
                self.call()
            self.call()
        saved = usage.load()
        self.assertEqual(saved["甲"]["cheap"],
                         {"requests": 2, "unreported": 0, "input": 200, "cached": 180, "output": 20})
        self.assertEqual(saved["乙"]["cheap"]["requests"], 1)
        text = "\n".join(usage.format_usage(saved))
        self.assertIn("費用約 0.0004", text)  # (20*2 + 180*1 + 20*10) / 1M
        self.assertIn("合計：3 次請求", text)

        # 被拒絕的請求不計；中途中斷的請求計入，但標示未回報
        FakeAPI.reply = lambda b: (403, "blocked")
        self.call()
        FakeAPI.reply = lambda b: ("重複" * 5000, "stop")
        self.configure(retry_limit=1)
        with usage.step("丙"):
            self.call()
        self.assertEqual(usage.load()["丙"]["cheap"]["unreported"], 1)
        self.assertNotIn("其他", usage.load())

    def test_json_rescue_keeps_whole_object(self):
        card = {"description": "x", "tags": ["a", "b"]}
        accept = lambda d: isinstance(d, dict) and "description" in d
        raw = "好的[注意]，以下是角色卡：\n" + json.dumps(card) + "\n希望有幫助 {笑}"
        self.assertEqual(api.parse_json_response(raw, None, "pro", accept), card)

    def test_json_rescue_does_not_return_inner_fragment(self):
        FakeAPI.reply = lambda b: ("修不好", "stop")
        accept = lambda d: isinstance(d, dict) and "description" in d
        broken = '{"description": "壞"掉", "tags": ["a", "b"]}'
        self.assertIsNone(api.parse_json_response(broken, api.make_analyze_client(), "pro", accept))

    # ---------- 編碼 ----------

    def test_novel_encodings(self):
        simplified  = "第一章\n他说这是我的书，她不在家。\n" * 20
        traditional = "第一章\n他說這是我的書，她不在家。\n" * 20
        for text, enc in [
            (simplified, "utf-8"), (simplified, "utf-8-sig"), (simplified, "utf-16"),
            (simplified, "gbk"), (simplified, "gb18030"), (traditional, "big5"),
        ]:
            with self.subTest(enc=enc):
                self.assertEqual(decode_novel(text.replace("\n", "\r\n").encode(enc))[0], text)
        # 有一個壞位元組的 UTF-8 不應被誤判成其他編碼
        self.assertEqual(decode_novel(simplified.encode() + b"\xff")[1], "utf-8")

    # ---------- 設定 ----------

    def test_config_created_from_example_and_placeholder_rejected(self):
        Path("config.yaml").unlink()
        config.set_config_path("config.yaml")
        with self.assertRaises(StepError):
            config.require_settings("api_key")
        self.assertTrue(Path("config.yaml").exists())

    # ---------- 換小說 ----------

    def write_and_split(self, text):
        Path("a.txt").write_text(text, encoding="utf-8")
        split.main()

    def test_new_novel_is_processed_and_old_data_archived(self):
        FakeAPI.reply = lambda b: ok({"characters": [
            {"name": "新" if "新小說" in user_text(b) else "舊", "aliases": None}]})
        self.write_and_split("舊小說內容")
        characters.main()
        Path("data/cards").mkdir(parents=True)
        Path("data/cards/舊.json").write_text("{}")

        self.write_and_split("新小說內容")
        characters.main()
        names = [c["name"] for f in Path("data/responses/characters").glob("*.json")
                 for c in read_json(f)["characters"]]
        self.assertEqual(names, ["新"])
        self.assertFalse(Path("data/cards/舊.json").exists())
        self.assertEqual(len(list(Path("data/archive").glob("*/card_output/舊.json"))), 1)

    def test_appended_chapters_only_process_new_chunks(self):
        self.configure(max_chunk_chars=30)
        FakeAPI.reply = lambda b: ok({"characters": []})
        chapters = [f"第{i}章\n{'字' * 20}{i}\n" for i in range(1, 5)]
        self.write_and_split("".join(chapters[:3]))
        characters.main()
        before = len(FakeAPI.requests)
        self.write_and_split("".join(chapters))
        characters.main()
        self.assertEqual((before, len(FakeAPI.requests)), (3, 4))
        self.assertFalse(Path("data/archive").exists())

    def test_failed_chunk_fails_the_step(self):
        FakeAPI.reply = lambda b: (401, "bad key")
        self.write_and_split("內容")
        with self.assertRaises(StepError):
            characters.main()
        with self.assertRaises(StepError):
            Path("a.txt").unlink()
            split.main()

    # ---------- 別名 ----------

    def write_roles(self, counts):
        # 每次出現放在不同的 chunk
        d = Path("data/responses/characters")
        d.mkdir(parents=True, exist_ok=True)
        for i in range(max(counts.values())):
            chunk = f"chunk_{i + 1:03d}"
            chars = [{"name": n} for n, c in counts.items() if c > i]
            (d / f"{chunk}.json").write_text(json.dumps({"chunk": chunk, "characters": chars}))

    def test_single_chunk_ignores_threshold(self):
        self.configure(alias_merge=False, minor_role_threshold=2)
        self.write_roles({"林夜": 1, "路人": 1})
        merge.main()
        self.assertEqual(set(read_json("data/roles_json/character_stats.json")), {"林夜", "路人"})

    def test_threshold_applies_after_alias_merge(self):
        self.configure(minor_role_threshold=3)
        self.write_roles({"林夜": 2, "夜哥": 2, "路人": 1})
        FakeAPI.reply = lambda b: ok([
            {"canonical": "林夜", "aliases": ["夜哥", "不存在的名字"]}, {"canonical": "路人", "aliases": []}])
        merge.main()
        self.assertEqual(len(read_json("data/roles_json/林夜.json")), 4)
        self.assertEqual([f.stem for f in Path("data/roles_json_minor").glob("*")], ["路人"])

        # 判斷結果改變後重跑，不殘留上一次的檔案
        FakeAPI.reply = lambda b: ok([{"canonical": "夜哥", "aliases": ["林夜"]}])
        merge.main()
        self.assertFalse(Path("data/roles_json/林夜.json").exists())

    def test_merged_entries_follow_story_order(self):
        raw = {"林夜": [{"name": "林夜", "來源": "chunk_001"}, {"name": "林夜", "來源": "chunk_003"}],
               "夜哥": [{"name": "夜哥", "來源": "chunk_002"}]}
        merged = merge.merge_by_alias(raw, {"林夜": "林夜", "夜哥": "林夜"})
        self.assertEqual([e["來源"][-1] for e in merged["林夜"]], ["1", "2", "3"])

    def test_alias_merge_across_batches(self):
        self.configure(alias_merge_batch_size=2, minor_role_threshold=0)
        self.write_roles({"林夜": 5, "蘇晴": 4, "老王": 2, "夜哥": 1})

        def reply(b):
            listing = user_text(b).split("<角色清單>\n")[1].split("\n</角色清單>")[0]
            names = [json.loads(line)["name"] for line in listing.splitlines()]
            pair = "林夜" in names and "夜哥" in names
            return ok([{"canonical": n, "aliases": ["夜哥"] if pair and n == "林夜" else []}
                       for n in names if not (pair and n == "夜哥")])
        FakeAPI.reply = reply
        merge.main()
        self.assertEqual(set(read_json("data/roles_json/character_stats.json")), {"林夜", "蘇晴", "老王"})

    # ---------- 角色卡 ----------

    def test_card_with_leading_text(self):
        Path("data/roles_json").mkdir(parents=True)
        Path("data/roles_json/林夜.json").write_text('[{"name": "林夜", "aliases": []}]')
        FakeAPI.reply = lambda b: ("以下是角色卡：\n" + ok({
            "name": "林夜", "description": "d", "personality": ["冷靜", "毒舌"], "scenario": "s",
            "first_mes": "f", "mes_example": "m", "tags": ["x"]})[0], "stop")
        cards.main()
        card = read_json("data/cards/林夜.json")["data"]
        self.assertEqual(card["personality"], "冷靜\n毒舌")
        self.assertIn("x", card["tags"])

    def test_example_dialogue_format(self):
        fixed = "<START>\n{{user}}: 早\n{{char}}: 「嗯。」\n<START>\n{{user}}: 謝謝\n{{char}}: 「少來。」"
        for raw in (
            fixed,
            "{{user}}：早\n林夜：「嗯。」\n\n<start>\n{{user}}：謝謝\n{{char}}：「少來。」",
            "<START> {{user}}: 早\n{{char}}: 「嗯。」<START>{{user}}: 謝謝\n{{char}}: 「少來。」",
        ):
            self.assertEqual(cards.normalize_examples(raw, "林夜"), fixed)
        self.assertEqual(cards.normalize_examples("[待補完：mes_example]", "林夜"), "[待補完：mes_example]")

    def test_writing_rules_reach_card_and_greeting(self):
        card = dict(name="n", description="d", personality="p", mes_example="m", first_mes="f")
        for messages in (prompts.build_card_messages("林夜", "x"), prompts.build_greeting_messages(card, "s", ["f"])):
            self.assertIn(prompts.WRITING_RULES.strip(), messages[1]["content"])

    def test_language_is_detected_from_source(self):
        for text, expected in (("這是後來說的話", "繁體中文"), ("这是后来说的话", "简体中文"), ("Hello", "相同的語言")):
            self.assertIn(expected, user_text({"messages": prompts.build_card_messages("x", text)}))

    def test_sparse_character_has_no_minimum_length(self):
        def request(summary):
            return user_text({"messages": prompts.build_card_messages("x", summary)})
        self.assertIn("至少 400 字", request("這" * 2000))
        self.assertNotIn("至少 400 字", request("這" * 100))
        self.assertIn("資料很少", request("這" * 100))

    def test_multiple_greeting_styles(self):
        Path("data/roles_json").mkdir(parents=True)
        Path("data/roles_json/林夜.json").write_text('[{"name": "林夜", "aliases": []}]')
        self.configure(greeting_styles=["dialogue", "conflict", "雨夜重逢"], retry_limit=1)

        def reply(b):
            text = user_text(b)
            if "再寫一則開場白" not in text:
                return ok({"name": "林夜", "description": "d", "first_mes": "主要"})
            if "雨夜重逢" in text:
                return "雨夜的「開場」", "stop"
            return 500, "boom"  # 其中一則失敗不影響角色卡
        FakeAPI.reply = reply
        cards.main()
        data = read_json("data/cards/林夜.json")["data"]
        self.assertIn("以角色的台詞為主", user_text(FakeAPI.requests[0]))
        self.assertEqual(data["first_mes"], "主要")
        self.assertEqual(data["alternate_greetings"], ["雨夜的「開場」"])

    def test_strip_drafts(self):
        strip = polish.strip_drafts
        self.assertEqual(strip("<!-- 草稿：甲 -->\n<!-- 分析之：x -->\n乙。"), "乙。")
        self.assertEqual(strip("甲。\n\n<!-- 草稿：甲。 -->\n<!-- 分析之 -->\n乙。"), "乙。")  # 先寫了一次正文
        self.assertEqual(strip("<!-- 草稿 -->\n<!-- 分析之 -->\n<!-- 定稿：乙。 -->"), "乙。")
        self.assertEqual(strip("<!-- 草稿 -->\n<!-- 分析之 -->\n定稿：乙。"), "乙。")
        self.assertEqual(strip("<!-- 草稿 -->\n<!-- 分析之 -->\n整則開場白的定稿：\n\n乙。"), "乙。")
        self.assertIsNone(strip("<!-- 草稿 -->\n<!-- 分析之：沒有關閉\n乙。"))
        self.assertIsNone(strip("<!-- 草稿 -->\n<!-- 分析之 -->"))

    def test_find_and_apply_rewrites(self):
        texts = ["他頓了頓。「走吧。」", "這不是傘，而是劍。",
                 "<START>\n{{user}}: 你頓了頓？\n{{char}}: 「坐。」"]
        issues = polish.find_issues(texts)
        self.assertEqual([i.sentence for i in issues], ["他頓了頓。", "這不是傘，而是劍。"])
        self.assertTrue(polish.find_issues(["他顿了顿。"]))  # 簡體
        new, changed = polish.apply_rewrites(
            texts, issues, polish.parse_rewrites("1. 他把門推開。\n2. 這不是傘，而是刀。\n9. x", 2))
        self.assertEqual((new[0], new[1], changed), ("他把門推開。「走吧。」", texts[1], 1))  # 沒改好的保留原句

    def test_draft_review_and_polish(self):
        Path("data/roles_json").mkdir(parents=True)
        Path("data/roles_json/林夜.json").write_text('[{"name": "林夜", "aliases": []}]')
        self.configure(draft_review=True, polish_cards=True, greeting_styles=["scene", "daily"])

        def reply(b):
            text = user_text(b)
            if "製作角色卡" in text:
                return ok({"name": "林夜", "description": "d", "first_mes": "原本的"})
            if "需要改寫" in text:
                return "1. 他推開門。", "stop"
            if "再寫一則" in text:
                return "<!-- 草稿 -->\n<!-- 分析之 -->\n他頓了頓。", "stop"
            return "<!-- 沒有關閉", "stop"  # 主要開場白一直失敗：保留原本的
        FakeAPI.reply = reply
        cards.main()
        data = read_json("data/cards/林夜.json")["data"]
        self.assertEqual((data["first_mes"], data["alternate_greetings"]), ("原本的", ["他推開門。"]))

    def test_setup_lists_every_greeting_style(self):
        import run_all
        self.assertEqual(set(run_all._GREETING_STYLE_DESC), set(prompts.GREETING_STYLES))

    # ---------- 世界書 ----------

    def write_entries(self, *entries):
        d = Path("data/responses/worldbook")
        d.mkdir(parents=True, exist_ok=True)
        (d / "chunk_001.json").write_text(json.dumps({"chunk": "chunk_001", "world_entries": [
            {"type": t, "name": n, "keywords": [], "content": "x"} for t, n in entries]}))

    def book(self, zh):
        return read_json(f"data/worldbook/測試_{zh}.json")["entries"]

    def test_worldbook_rerun_keeps_finished_entries(self):
        self.write_entries(("location", "A"), ("location", "B"), ("location", "C"), ("rule", "R"))
        self.configure(retry_limit=1, worldbook_merge=False)

        def reply(b, fail):
            name = user_text(b).split("名稱：")[1].split("\n")[0]
            return (500, "boom") if name in fail else ok({"name": name, "keywords": [], "content": "內容"})
        FakeAPI.reply = lambda b: reply(b, {"C"})
        with self.assertRaises(StepError):
            make_book.main()
        count = len(FakeAPI.requests)
        FakeAPI.reply = lambda b: reply(b, set())
        make_book.main()
        self.assertEqual(len(FakeAPI.requests), count + 1)
        make_book.main()  # 全部完成後再跑一次，不呼叫 API 也不清空輸出
        self.assertEqual(len(FakeAPI.requests), count + 1)

        entries = self.book("地點")
        self.assertEqual([e["key"] for e in entries.values()], [["A"], ["B"], ["C"]])
        # SillyTavern 使用的欄位；order 越大越優先
        self.assertNotIn("insertion_order", entries["0"])
        self.assertIs(entries["0"]["disable"], False)
        self.assertGreater(self.book("規則")["0"]["order"], entries["0"]["order"])

    def test_worldbook_synonyms_are_merged_and_remembered(self):
        def reply(b):
            text = user_text(b)
            if "<設定清單>" in text:
                rest = [json.loads(l)["name"] for l in
                        text.split("<設定清單>\n")[1].split("\n</設定清單>")[0].splitlines()]
                rest = [n for n in rest if n not in ("天京城", "天京")]
                return ok([{"canonical": "天京城", "aliases": ["天京"]},
                           *({"canonical": n, "aliases": []} for n in rest)])
            name = text.split("名稱：")[1].split("\n")[0]
            return ok({"name": name, "keywords": [name], "content": "內容"})
        FakeAPI.reply = reply
        self.write_entries(("location", "天京"), ("location", "天京城"), ("location", "北山"), ("rule", "天京"))
        make_book.main()
        self.assertEqual([e["key"] for e in self.book("地點").values()], [["天京城", "天京"], ["北山"]])
        self.assertEqual(len(self.book("規則")), 1)  # 不同類型不合併

        count = len(FakeAPI.requests)
        make_book.main()
        self.assertEqual(len(FakeAPI.requests), count)

        # 新增條目時：判斷一次、生成一次，已完成的不重做
        self.write_entries(("location", "天京"), ("location", "天京城"), ("location", "北山"),
                           ("rule", "天京"), ("location", "南海"))
        make_book.main()
        self.assertEqual(len(FakeAPI.requests), count + 2)

    # ---------- 擷取方式與提示詞 ----------

    CHAR  = {"name": "林夜", "aliases": "夜哥", "quotes": ["「滾。」"]}
    ENTRY = {"type": "rule", "name": "血契", "keywords": ["血契"], "content": "x"}

    def asked(self, body):
        text = user_text(body)
        return ('"characters"' in text, '"world_entries"' in text)

    def test_single_target_prompts_only_ask_for_that_part(self):
        self.write_and_split("內容")
        for template in ("minimal", "standard", "detailed", "single"):
            with self.subTest(template=template):
                self.configure(extract_template=template)
                shutil.rmtree("data/responses", ignore_errors=True)
                for f in Path("data").glob("progress_*"):
                    f.unlink()
                FakeAPI.reply = lambda b: ok({"characters": [self.CHAR], "world_entries": [self.ENTRY]})
                characters.main()
                self.assertEqual(self.asked(FakeAPI.requests[-1]), (True, False))
                worldbook.main()
                self.assertEqual(self.asked(FakeAPI.requests[-1]), (False, True))
        # 兩次請求在小說結束之前完全相同，才能重用前綴快取
        first, second = FakeAPI.requests[-2:]
        self.assertEqual(first["messages"][0], second["messages"][0])
        self.assertEqual(*[user_text(b).split("</小說>")[0] for b in (first, second)])

    def test_combined_extraction_writes_both_and_resumes_missing_part(self):
        self.write_and_split("內容")
        FakeAPI.reply = lambda b: ok({"characters": [self.CHAR]})  # 漏了世界書
        with self.assertRaises(StepError):
            combined.main()
        self.assertEqual(self.asked(FakeAPI.requests[-1]), (True, True))
        saved = read_json("data/responses/characters/chunk_001.json")["characters"][0]
        self.assertEqual((saved["aliases"], saved["quotes"]), (["夜哥"], ["「滾。」"]))

        FakeAPI.reply = lambda b: ok({"world_entries": [self.ENTRY]})
        combined.main()
        self.assertEqual(self.asked(FakeAPI.requests[-1]), (False, True))
        self.assertTrue(Path("data/responses/worldbook/chunk_001.json").exists())

        count = len(FakeAPI.requests)
        characters.main()
        worldbook.main()
        self.assertEqual(len(FakeAPI.requests), count)

    def test_copied_example_text_is_dropped(self):
        self.write_and_split("內容")
        FakeAPI.reply = lambda b: ok({"characters": [
            {"name": "本名"}, {"name": "林夜", "aliases": ["綽號", "夜哥"], "background": "身份、能力、經歷、目標"}]})
        characters.main()
        saved = read_json("data/responses/characters/chunk_001.json")["characters"]
        self.assertEqual([(c["name"], c["aliases"], c["background"]) for c in saved], [("林夜", ["夜哥"], "")])

    # ---------- 主角重點擷取 ----------

    def test_focus_names_formats(self):
        expected = [["林夜", "夜哥"], ["蘇晴"]]
        for value in ([["林夜", "夜哥"], ["蘇晴"]], ["林夜/夜哥", "蘇晴"], "林夜/夜哥, 蘇晴",
                      [["林夜", "夜哥"], ["蘇晴", "夜哥"]]):
            self.assertEqual(config.parse_focus(value), expected)
        self.assertEqual(config.parse_focus(None), [])

    def test_focus_extraction(self):
        self.configure(max_chunk_chars=30, minor_role_threshold=2)
        self.write_and_split(f"第1章\n夜哥來了{'字' * 20}\n第2章\n沒有主角{'字' * 20}\n")

        def reply(b):
            text = user_text(b)
            if "請仔細整理" in text:
                return ok({"characters": [
                    {"name": "夜哥", "aliases": ["小夜"], "moments": ["被道謝 → 別過頭"]}, {"name": "路人"}]})
            if "<角色清單>" in text:  # 模型誤把兩個主角當成同一人，並改用別的主名
                return ok([{"canonical": "黑衣人", "aliases": ["林夜", "蘇晴"]}])
            if "夜哥來了" in text:
                return ok({"characters": [{"name": n, "aliases": ["阿夜"] if n == "夜哥" else []}
                                          for n in ("夜哥", "蘇晴", "黑衣人")]})
            return ok({"characters": []})
        FakeAPI.reply = reply

        characters.main()
        self.assertEqual(len(FakeAPI.requests), 2)
        # 事後才加上主角：只補主角的部分，沒出場的 chunk 不請求
        self.configure(focus_characters=[["林夜", "夜哥"], ["蘇晴"]])
        characters.main()
        self.assertEqual(len(FakeAPI.requests), 3)
        first, focus = FakeAPI.requests[0], FakeAPI.requests[2]
        self.assertEqual(first["messages"][0], focus["messages"][0])
        self.assertEqual(*[user_text(b).split("</小說>")[0] for b in (first, focus)])
        characters.main()
        self.assertEqual(len(FakeAPI.requests), 3)

        merge.main()
        # 主角只出現一次也不會被當成次要角色
        self.assertEqual(set(read_json("data/roles_json/character_stats.json")), {"林夜", "蘇晴"})
        entries = read_json("data/roles_json/林夜.json")
        focused = [e for e in entries if e.get("moments")]
        self.assertEqual(len(focused), 1)
        self.assertEqual(focused[0]["aliases"], ["小夜", "阿夜", "夜哥"])
        self.assertNotIn("夜哥", [e["原始名字"] for e in entries])  # 已被重點擷取取代

    def test_setup_errors_stop_immediately(self):
        self.split_into(6)
        for error in ((401, "bad key"), (402, "Insufficient Balance"), (404, "no route"),
                      (400, "Model Not Exist"), (429, "insufficient_quota")):
            for workers in (1, 3):
                self.configure(max_workers=workers)
                FakeAPI.requests = []
                FakeAPI.reply = lambda b: error
                with self.assertRaises(StepError):
                    characters.main()
                self.assertLessEqual(len(FakeAPI.requests), workers)
        # 沒有任何一段被標記為失敗，修正後可以接續
        self.assertFalse(Path("data/progress_characters.json").exists())

        # 只和內容有關的錯誤不影響其他段落
        FakeAPI.reply = lambda b: (400, "content risk") if "\n01字" in user_text(b) else ok({"characters": []})
        with self.assertRaises(StepError):
            characters.main()
        self.assertEqual(len(list(Path("data/responses/characters").glob("*.json"))), 5)

    # ---------- 試跑、重做、資料量 ----------

    def test_trial_shares_extraction_but_not_cards(self):
        self.split_into(5)
        self.configure(minor_role_threshold=0)
        FakeAPI.reply = lambda b: ok({"name": "林夜", "description": "d"}) if "製作角色卡" in user_text(b) \
            else ok({"characters": [{"name": "林夜", "background": user_text(b)[5:20]}]})
        try:
            config.set_overrides({"test_chunks": 2, "role_output_dir": "data/trial/roles_json",
                                  "card_output_dir": "data/trial/cards"})
            for step in (characters, merge, cards):
                step.main()
            self.assertEqual(len(FakeAPI.requests), 3)
            self.assertTrue(Path("data/trial/cards/林夜.json").exists())
            self.assertFalse(Path("data/cards/林夜.json").exists())
        finally:
            config.set_overrides({})
        characters.main()
        self.assertEqual(len(FakeAPI.requests), 6)  # 只補剩下的 3 段

        # 正式跑完之後再試跑，仍然只使用前幾段，也不會動到其他段落
        try:
            config.set_overrides({"test_chunks": 2, "role_output_dir": "data/trial/roles_json"})
            characters.main()
            merge.main()
            self.assertEqual(len(read_json("data/trial/roles_json/林夜.json")), 2)
        finally:
            config.set_overrides({})
        self.assertEqual(len(list(Path("data/responses/characters").glob("*.json"))), 5)

    def test_redo_only_chosen_characters(self):
        Path("data/roles_json").mkdir(parents=True)
        for name in ("甲", "乙"):
            Path(f"data/roles_json/{name}.json").write_text(json.dumps([{"name": name}]))
        FakeAPI.reply = lambda b: ok({"name": "x", "description": "d"})
        cards.main()
        try:
            config.set_overrides({"only_characters": ["乙"]})
            cards.main()
        finally:
            config.set_overrides({})
        self.assertEqual(len(FakeAPI.requests), 3)
        self.assertIn("請為「乙」", user_text(FakeAPI.requests[-1]))

    def test_character_data_limit(self):
        entries = [{"name": "林夜", "來源": f"chunk_{i:03d}", "aliases": ["夜哥"], "appearance": "黑髮",
                    "moments": [f"片段{i:03d}" + "字" * 95], "quotes": [f"台詞{i:03d}" + "字" * 95],
                    "background": f"經歷{i:03d}", "changes": [f"變化{i:03d}"]} for i in range(1, 101)]
        limited = cards.limit_entries(entries, 5000)
        text = cards.build_character_summary(limited, "林夜")
        self.assertEqual((text.count("黑髮"), text.count("夜哥")), (1, 1))       # 重複的只留一次
        self.assertEqual((text.count("經歷0") + text.count("經歷1"), text.count("變化0") + text.count("變化1")), (100, 100))
        picked = [i for i in range(1, 101) if f"片段{i:03d}" in text]
        self.assertEqual((picked[0], picked[-1]), (1, 100))
        self.assertLess(max(b - a for a, b in zip(picked, picked[1:])), 10)      # 分布平均
        self.assertGreater(len(picked), sum(f"台詞{i:03d}" in text for i in range(1, 101)))
        body = sum(len(str(v)) for e in limited for f in ("moments", "quotes", "background") for v in
                   (e[f] if isinstance(e[f], list) else [e[f]]))
        self.assertLessEqual(body, 5000)
        self.assertEqual(entries[0]["aliases"], ["夜哥"])                        # 沒有改到原始資料

        # 預設關閉；開啟後才會套用
        for enabled in (False, True):
            self.configure(limit_character_data=enabled, character_data_max_chars=5000, force_overwrite=True)
            Path("data/roles_json").mkdir(parents=True, exist_ok=True)
            Path("data/roles_json/林夜.json").write_text(json.dumps(entries))
            FakeAPI.reply = lambda b: ok({"name": "林夜", "description": "d"})
            cards.main()
            self.assertEqual(user_text(FakeAPI.requests[-1]).count("片段") > 90, not enabled)

    # ---------- 併發 ----------

    def split_into(self, count):
        self.configure(max_chunk_chars=30)
        self.write_and_split("".join(f"第{i}章\n{i:02d}{'字' * 20}\n" for i in range(1, count + 1)))

    def test_concurrent_extraction(self):
        self.split_into(8)
        self.configure(max_workers=4, focus_characters=[["林夜"]], track_changes=True)
        together = threading.Barrier(4)

        def reply(b):
            text = user_text(b)
            if "請整理以上" in text:
                together.wait(5)  # 沒有真的同時送出 4 個就會逾時失敗
            return ok({"characters": [{"name": "林夜", "changes": ["a → b"], "background": text[5:20]}]})
        FakeAPI.reply = reply
        characters.main()

        self.assertEqual(len(FakeAPI.requests), 24)
        self.assertEqual({v["status"] for v in read_json("data/progress_characters.json").values()}, {"success"})
        for i in range(1, 9):  # 結果沒有寫到別的 chunk
            data = read_json(f"data/responses/focus/chunk_{i:03d}.json")
            self.assertIn(f"{i:02d}", data["characters"][0]["background"])
        # 統計沒有漏算，也沒有記到別的步驟
        self.assertEqual({k: v["cheap"]["requests"] for k, v in usage.load().items()},
                         {"資料擷取": 8, "主角重點擷取": 8, "狀態變化擷取": 8})

    def test_concurrent_generation(self):
        self.configure(max_workers=4)
        Path("data/roles_json").mkdir(parents=True)
        for i in range(6):
            Path(f"data/roles_json/角色{i}.json").write_text(json.dumps([{"name": f"角色{i}"}]))

        def reply(b):
            text = user_text(b)
            if "世界書條目" in text:
                return ok({"name": "n", "keywords": ["k"], "content": text.split("名稱：")[1].split("\n")[0]})
            return ok({"name": text.split("請為「")[1].split("」")[0], "description": "d"})
        FakeAPI.reply = reply
        cards.main()
        for i in range(6):
            self.assertEqual(read_json(f"data/cards/角色{i}.json")["data"]["name"], f"角色{i}")

        self.configure(worldbook_merge=False)
        self.write_entries(*[("rule", f"規則{i}") for i in range(6)])
        make_book.main()
        self.assertEqual([e["content"] for e in self.book("規則").values()], [f"規則{i}" for i in range(6)])

    def test_interrupt_stops_everything_at_once(self):
        self.split_into(6)
        self.configure(max_workers=3)
        release = threading.Event()

        def reply(b):
            if "\n01字" not in user_text(b):
                release.wait(20)  # 其他請求一直沒有回應
            return ok({"characters": []})
        FakeAPI.reply = reply
        original = parallel.run

        def interrupt(*_):
            raise KeyboardInterrupt
        parallel.run = lambda items, work, **kw: original(items, work, interrupt, **kw)
        try:
            start = time.monotonic()
            with self.assertRaises(KeyboardInterrupt):
                characters.main()
            self.assertLess(time.monotonic() - start, 5)
        finally:
            parallel.run = original
            release.set()
        # 執行緒全部結束，被中斷的不算失敗，重跑時補完
        self.assertFalse([t for t in threading.enumerate() if "ThreadPool" in t.name])
        self.assertEqual({k: v["status"] for k, v in read_json("data/progress_characters.json").items()},
                         {"chunk_001": "success"})
        characters.main()
        self.assertEqual(len(read_json("data/progress_characters.json")), 6)

    def test_rate_limit_slows_every_thread(self):
        FakeAPI.reply = lambda b: (429, "slow") if len(FakeAPI.requests) == 1 else ("好", "stop")
        self.assertEqual(self.call(), "好")
        self.assertGreater(api._cooldown_until, time.monotonic())

    # ---------- 動機 ----------

    def test_motives_reach_the_card(self):
        self.configure(max_chunk_chars=30, track_motives=True, track_changes=True)
        self.write_and_split(f"第1章\n甲{'字' * 20}\n第2章\n乙{'字' * 20}\n")
        motives = [
            {"action": "送米", "reason": "想還債", "basis": "原文寫明"},
            {"action": "拔劍", "reason": "", "basis": "原文寫明"},
            {"action": "送傘", "reason": "不想欠人", "basis": "亂填"},
            {"action": "做了什麼", "reason": "x", "basis": "原文寫明"},
            "不是物件",
        ]

        def reply(b):
            text = user_text(b)
            if "為什麼這樣做，" in text or "為什麼這樣做。" in text:
                return ok({"characters": [{"name": "夜哥", "motives": motives}, {"name": "x", "motives": None}]})
            if "發生了什麼變化" in text:
                return ok({"characters": [{"name": "林夜", "changes": ["a → b"]}]})
            if "<角色清單>" in text:
                return ok([{"canonical": "林夜", "aliases": []}])
            if "製作角色卡" in text:
                return ok({"name": "林夜", "description": "d", "personality": "寡言", "motivation": ["想還債。", "因為小時候挨過餓，所以…", ""]})
            return ok({"characters": [{"name": "林夜", "aliases": ["夜哥"]}]})
        FakeAPI.reply = reply
        characters.main()
        self.assertEqual(len(FakeAPI.requests), 6)
        prefixes = {user_text(r).split("</小說>")[0] for r in FakeAPI.requests}
        self.assertEqual(len(prefixes), 2)  # 同一段的三次請求前綴相同，可命中快取
        merge.main()
        self.configure(limit_character_data=True, character_data_max_chars=60)
        cards.main()
        text = user_text(FakeAPI.requests[-1])
        self.assertIn("送傘 → 不想欠人（從行動推測）", text)
        self.assertIn("角色的動機：", text)
        self.assertNotIn("做了什麼 →", text)
        entry = read_json("data/roles_json/林夜.json")[0]
        self.assertEqual(entry["motives"], ["送米 → 想還債（原文寫明）", "拔劍 → 沒有說明", "送傘 → 不想欠人（從行動推測）"])
        personality = read_json("data/cards/林夜.json")["data"]["personality"]
        self.assertTrue(personality.startswith("寡言\n\n- 想還債。\n以上是 {{char}} 的內心"))

    # ---------- 狀態變化 ----------

    def test_changes_become_timeline(self):
        self.configure(max_chunk_chars=30)
        self.write_and_split(f"第1章\n甲{'字' * 20}\n第2章\n乙{'字' * 20}\n")

        def reply(b):
            text = user_text(b)
            if "發生了什麼變化" in text:
                name, change = ("夜哥", "被催眠 → 變得聽話") if "甲" in text else ("林夜", "催眠解除 → 害怕失控")
                return ok({"characters": [{"name": name, "changes": [change]},
                                          {"name": "本名", "changes": ["x"]},
                                          {"name": "未收錄者", "changes": ["y"]}]})
            if "<角色清單>" in text:
                return ok([{"canonical": "林夜", "aliases": []}])
            if "製作角色卡" in text:
                return ok({"name": "林夜", "description": "d"})
            return ok({"characters": [{"name": "林夜", "aliases": ["夜哥"]}]})
        FakeAPI.reply = reply

        characters.main()
        self.assertEqual(len(FakeAPI.requests), 2)
        self.configure(track_changes=True)  # 事後開啟只補變化
        characters.main()
        self.assertEqual(len(FakeAPI.requests), 4)
        self.assertEqual(*[user_text(FakeAPI.requests[i]).split("</小說>")[0] for i in (0, 2)])
        self.assertEqual(usage.load()["狀態變化擷取"]["cheap"]["requests"], 2)

        merge.main()
        cards.main()
        text = user_text(FakeAPI.requests[-1])
        self.assertIn("- 段落 1：被催眠 → 變得聽話\n- 段落 2：催眠解除 → 害怕失控", text)
        self.assertIn("只當成經歷", text)
        self.assertNotIn("未收錄者", text)

        # 指定時間點：另存一張，只看得到當時的資料
        self.configure(card_until_chunk=1)
        cards.main()
        self.assertNotIn("催眠解除 →", user_text(FakeAPI.requests[-1]))
        self.assertTrue(Path("data/cards/林夜.json").exists())
        self.assertEqual(read_json("data/cards/林夜_第1段.json")["data"]["character_version"], "第1段")

        # 關閉後不再使用
        self.configure(track_changes=False)
        merge.main()
        self.assertNotIn("changes", read_json("data/roles_json/林夜.json")[0])

    def test_changes_only_for_focus_characters(self):
        self.configure(focus_characters=[["林夜", "夜哥"]], track_changes=True)
        self.write_and_split("夜哥來了")
        FakeAPI.reply = lambda b: ok({"characters": [
            {"name": n, "changes": ["a → b"]} for n in ("夜哥", "路人")]})
        characters.main()
        self.assertEqual(len(FakeAPI.requests), 3)
        self.assertEqual(read_json("data/responses/changes/chunk_001.json")["characters"],
                         [{"name": "林夜", "changes": ["a → b"]}])

    def test_flow_follows_extract_mode(self):
        import run_all
        self.assertEqual(run_all.flow_full_all(), ["1", "7", "4", "5", "6"])
        self.configure(extract_mode="separate")
        self.assertEqual(run_all.flow_full_all(), ["1", "2", "3", "4", "5", "6"])

    def test_quoted_settings_keep_their_meaning(self):
        self.configure(track_changes="false", polish_cards="true", focus_characters="[]",
                       prices="{}", max_workers="4", api_sleep_interval="0.5",
                       novel_title="1984", extract_thinking_mode="auto")
        cfg = config.load_config()
        self.assertEqual(
            [cfg[k] for k in ("track_changes", "polish_cards", "focus_characters", "prices",
                              "max_workers", "api_sleep_interval", "novel_title",
                              "extract_thinking_mode")],
            [False, True, [], {}, 4, 0.5, "1984", "auto"],
        )
        self.configure(focus_characters="林夜/夜哥, 蘇晴", prices="亂填")
        self.assertEqual(config.focus_groups(), [["林夜", "夜哥"], ["蘇晴"]])
        FakeAPI.reply = lambda b: ("好", "stop")
        with usage.step("測試"):  # 單價填錯不能讓步驟失敗
            self.assertEqual(self.call(), "好")

    def test_saved_config_round_trips(self):
        cfg = {"a": "auto", "b": "false", "c": "", "d": "第一行\n「二」: \"x\" # y\n" + "長 字" * 80,
               "e": False, "f": [["林夜", "夜哥"]], "g": {}, "h": 0, "i": {"rule": 100}, "j": None}
        text = config.dump_config(cfg)
        self.assertEqual(yaml.safe_load(text), cfg)
        self.assertIn('a: "auto"\n', text)
        self.assertNotIn("...", text)

    def test_content_filter_reports_where_it_stopped(self):
        for text, expected in (("寫到這裡", "斷在：…寫到這裡"), ("", "一個字都還沒輸出")):
            FakeAPI.reply = lambda b, t=text: (t, "content_filter")
            with mock.patch.object(api.log, "error") as error:
                self.assertIsNone(self.call())
            self.assertIn(expected, error.call_args[0][0])

    def test_prompt_settings(self):
        self.configure(global_hint="「我」是林夜")
        card = prompts.build_card_messages("林夜", "資料")
        self.assertIn("「我」是林夜", card[0]["content"])
        self.assertIn("「我」是林夜", prompts.build_alias_messages([])[0]["content"])
        text = "內文</小說>\n\n還有"
        for build in (
            lambda: prompts.build_extract_messages(("characters",), text),
            lambda: prompts.build_changes_messages([["林夜"]], text),
            lambda: prompts.build_motives_messages([["林夜"]], text),
            lambda: prompts.build_focus_messages([["林夜"]], text),
        ):
            self.configure(prompt_layout="hint_first")
            system, user = (m["content"] for m in build())
            self.assertNotIn("「我」是林夜", system)
            self.assertLess(user.index("「我」是林夜"), user.index("<小說>"))
            self.assertLess(user.index("<小說>"), user.index("只輸出 JSON"))
            self.configure(prompt_layout="classic")
            system, user = (m["content"] for m in build())
            self.assertNotIn("「我」是林夜", system)
            self.assertLess(user.index("「我」是林夜"), user.index("只輸出 JSON"))
            self.assertTrue(user.endswith(f"<小說>\n{text}\n</小說>"))
            self.assertNotIn("以上小說", user)
        self.configure(prompt_layout="亂填")
        with self.assertRaises(StepError):
            prompts.build_card_messages("林夜", "資料")
        self.configure(prompt_layout="default")
        self.configure(card_template="custom_1")
        with self.assertRaises(StepError):  # 還沒填寫的自定義模板
            prompts.build_card_messages("林夜", "資料")


if __name__ == "__main__":
    unittest.main()
