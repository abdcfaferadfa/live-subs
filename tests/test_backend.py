import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from livesubs.translate.backend import Backend, Cancel, TranslateError, load_api_key


class Handler(BaseHTTPRequestHandler):
    mode = "ok"
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Handler.seen.append((dict(self.headers), body))
        mode = Handler.mode
        if mode == "http400":
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error":"bad param"}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def send(text):
            chunk = {"choices": [{"delta": {"content": text}}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
        try:
            if mode == "slow_first":
                time.sleep(1.0)
            send("今天")
            if mode == "stall":
                time.sleep(1.5)
            if mode == "slow_total":
                for _ in range(20):
                    time.sleep(0.1)
                    send("啊")
            if mode == "break":
                self.connection.close()
                return
            send("天气真好。")
            if mode == "length":
                chunk = {"choices": [{"delta": {}, "finish_reason": "length"}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


@pytest.fixture()
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    Handler.mode = "ok"
    Handler.seen = []
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()


def make(url, **kw):
    cfg = {"base_url": url, "model": "m", "prompt_style": "generic", "params": {"temperature": 0, "top_k": 1},
           "first_token_timeout": 0.5, "total_timeout": 1.0}
    cfg.update(kw)
    return Backend("t", cfg, api_key=kw.get("key"))


MSG = [{"role": "user", "content": "こんにちは"}]


def test_stream_ok(server):
    b = make(server)
    seen = []
    text, info = b.stream(MSG, on_delta=seen.append)
    assert text == "今天天气真好。"
    assert seen == ["今天", "今天天气真好。"]
    assert info["first_s"] <= info["total_s"] < 1
    headers, body = Handler.seen[0]
    assert body["stream"] is True and body["temperature"] == 0 and body["top_k"] == 1 and body["messages"] == MSG
    assert "Authorization" not in headers
    assert b.health()


def test_api_key_header(server):
    b = Backend("t", {"base_url": server, "api_key_env": "X"}, api_key="sk-test")
    b.stream(MSG)
    assert Handler.seen[0][0]["Authorization"] == "Bearer sk-test"


def test_first_token_timeout(server):
    Handler.mode = "slow_first"
    with pytest.raises(TranslateError) as e:
        make(server).stream(MSG)
    assert e.value.kind == "first_token_timeout"


def test_total_timeout(server):
    Handler.mode = "slow_total"
    with pytest.raises(TranslateError) as e:
        make(server).stream(MSG)
    assert e.value.kind == "total_timeout"


def test_stall_mid_stream(server):
    Handler.mode = "stall"
    with pytest.raises(TranslateError) as e:
        make(server).stream(MSG)
    assert e.value.kind == "total_timeout"


def test_broken_mid_stream_raises(server):
    Handler.mode = "break"
    # 服务器半路把连接关了（没有 [DONE]）：只拿到半句，不能当成翻完了
    with pytest.raises(TranslateError) as e:
        make(server).stream(MSG)
    assert e.value.kind == "broken"


def test_finish_reason_is_reported(server):
    Handler.mode = "length"
    text, info = make(server).stream(MSG)
    assert text == "今天天气真好。" and info["finish"] == "length"


def test_http_error(server):
    Handler.mode = "http400"
    with pytest.raises(TranslateError) as e:
        make(server).stream(MSG)
    assert e.value.kind == "http" and "bad param" in e.value.msg


def test_connect_error():
    b = make("http://127.0.0.1:9/v1")
    with pytest.raises(TranslateError) as e:
        b.stream(MSG)
    assert e.value.kind == "connect"
    assert not b.health()


def test_cancel(server):
    Handler.mode = "slow_total"
    b = make(server, total_timeout=10)
    c = Cancel()
    threading.Timer(0.3, c.cancel).start()
    t0 = time.monotonic()
    with pytest.raises(TranslateError) as e:
        b.stream(MSG, cancel=c)
    assert e.value.kind == "cancelled"
    assert time.monotonic() - t0 < 1.0


def test_cancel_while_waiting_for_first_token(server):
    """服务器还一个字没吐的时候取消：也要马上返回，不能等到超时。"""
    Handler.mode = "slow_first"
    b = make(server, first_token_timeout=5, total_timeout=10)
    c = Cancel()
    threading.Timer(0.2, c.cancel).start()
    t0 = time.monotonic()
    with pytest.raises(TranslateError) as e:
        b.stream(MSG, cancel=c)
    assert e.value.kind == "cancelled"
    assert time.monotonic() - t0 < 0.6


def test_load_api_key(tmp_path, monkeypatch):
    monkeypatch.delenv("MY_KEY", raising=False)
    f = tmp_path / "openai.env"
    assert load_api_key("MY_KEY", str(f)) is None
    f.write_text("# c\nMY_KEY=sk-file\n")
    assert load_api_key("MY_KEY", str(f)) == "sk-file"
    monkeypatch.setenv("MY_KEY", "sk-env")
    assert load_api_key("MY_KEY", str(f)) == "sk-env"          # 环境变量优先
    assert load_api_key("", str(f)) is None
