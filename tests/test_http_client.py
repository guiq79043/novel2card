# HTTP 客戶端測試：用本機伺服器重現各種 API 的回應方式

import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.http_client import ApiError, ChatClient


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    respond = None
    seen: list = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Handler.seen.append((self.path, dict(self.headers), body))
        Handler.respond(self)

    def do_GET(self):
        Handler.seen.append((self.path, dict(self.headers), None))
        self.whole(200, "text/plain", b"")

    def whole(self, status, content_type, data, **headers):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def events(self, *pieces, finish=True):
        """以 chunked 編碼送出；pieces 的切割位置不必和事件或字元邊界一致。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for piece in pieces:
            self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
            self.wfile.flush()
        if finish:
            self.wfile.write(b"0\r\n\r\n")
        self.close_connection = True

    def log_message(self, *args):
        pass


def event(text=None, finish=None):
    data = {"choices": [{"delta": {"content": text}, "finish_reason": finish}]}
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


DONE = b"data: [DONE]\n\n"


class HttpClientCase(unittest.TestCase):
    def setUp(self):
        Handler.seen = []
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def text(self, respond, base=None, key="k", timeout=5):
        Handler.respond = respond
        events = ChatClient(key, base or self.base).stream({"model": "m"}, timeout)
        return "".join(e["choices"][0]["delta"].get("content") or "" for e in events if e["choices"])

    def error(self, respond, **kw) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            self.text(respond, **kw)
        return caught.exception

    def test_stream_split_at_arbitrary_bytes(self):
        data = b": keep-alive\n\n" + event("林夜") + b"event: x\r\n" + event("「早」", "stop") + DONE
        for size in (1, 7, 1000):
            pieces = [data[i:i + size] for i in range(0, len(data), size)]
            self.assertEqual(self.text(lambda h: h.events(*pieces)), "林夜「早」")

    def test_request_format(self):
        for base in (self.base, self.base + "/", self.base + "/chat/completions"):
            self.text(lambda h: h.events(event("a", "stop"), DONE), base=base, key=" k\n")
        for path, headers, body in Handler.seen:
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(headers["Authorization"], "Bearer k")
            self.assertNotIn("urllib", headers["User-Agent"])
            self.assertEqual(body, {"model": "m", "stream": True})

    def test_missing_done_marker_is_fine_after_finish_reason(self):
        self.assertEqual(self.text(lambda h: h.events(event("a", "stop").rstrip())), "a")

    def test_interrupted_stream_is_an_error(self):
        for finish in (True, False):
            e = self.error(lambda h: h.events(event("a"), finish=finish))
            self.assertFalse(e.fatal)

    def test_error_inside_stream(self):
        e = self.error(lambda h: h.events(event("a"), b'data: {"error": {"message": "overloaded"}}\n\n'))
        self.assertIn("overloaded", str(e))

    def test_api_without_streaming(self):
        body = json.dumps({"choices": [{"message": {"content": "好"}, "finish_reason": "stop"}]}).encode()
        self.assertEqual(self.text(lambda h: h.whole(200, "application/json", body)), "好")

    def test_http_errors(self):
        e = self.error(lambda h: h.whole(429, "application/json", b'{"error": {"message": "slow down"}}'))
        self.assertEqual((e.status, "slow down" in str(e)), (429, True))
        e = self.error(lambda h: h.whole(422, "application/json", b'{"detail": [{"loc": ["temperature"]}]}'))
        self.assertIn("temperature", e.body)
        e = self.error(lambda h: h.whole(502, "text/html", b"<html>bad gateway"))
        self.assertEqual((e.status, e.fatal), (502, False))
        self.assertNotIn("<html>", str(e))
        e = self.error(lambda h: h.whole(400, "application/json", b'[{"error": {"message": "bad key"}}]'))
        self.assertEqual(str(e), "HTTP 400：bad key")

    def test_wrong_address(self):
        self.assertTrue(self.error(lambda h: h.whole(200, "text/html", b"<html>")).fatal)
        self.assertTrue(self.error(None, base="api.example.com/v1").fatal)
        self.assertTrue(self.error(None, base="file:///etc").fatal)
        self.assertTrue(self.error(None, key="填入你的key").fatal)

    def test_redirect_never_forwards_the_key(self):
        for status in (301, 302, 307, 308):
            e = self.error(lambda h: h.whole(status, "text/plain", b"", Location="/elsewhere"))
            self.assertTrue(e.fatal)
        self.assertEqual({path for path, _, _ in Handler.seen}, {"/v1/chat/completions"})

    def test_idle_timeout(self):
        release = threading.Event()

        def respond(h):
            h.events(event("a"), finish=False)
            h.wfile.flush()
            release.wait(5)
        Handler.respond = respond
        try:
            with self.assertRaises(OSError):
                self.text(respond, timeout=0.2)
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
