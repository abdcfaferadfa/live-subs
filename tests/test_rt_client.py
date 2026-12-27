"""realtime 档的网络部分：全部对着本机的假 websocket 服务器测，不连 OpenAI。"""
import asyncio
import base64
import json
import threading
import time

import pytest
import websockets

from livesubs import rt_client
from livesubs.rt_client import (FRAME_SECS, RealtimeClient, Resampler, classify_error_event, probe, scrub)
from livesubs.rt_usage import UsageMeter, read_usage

FRAME = b"\x01\x00" * 512


class FakeServer:
    """假的实时同传服务器。mode 决定它怎么捣乱。"""

    def __init__(self, mode="ok", status=None):
        self.mode = mode
        self.status = status            # 握手时直接回这个 HTTP 状态码
        self.flap_chunks = 1            # flap 模式：收到第几块声音时出一个字然后断
        self.connections = 0
        self.sessions = []              # 每次会话：{"bytes24k", "chunks", "closed", "update", "auth"}
        self.port = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._main()), daemon=True)
        self._thread.start()
        assert self._ready.wait(5)

    async def _main(self):
        self._stop = asyncio.Event()
        self.loop = asyncio.get_running_loop()

        def process_request(conn, req):
            if self.status:
                return conn.respond(self.status, "rejected\n")

        async with websockets.serve(self._handler, "127.0.0.1", 0, process_request=process_request) as srv:
            self.port = srv.sockets[0].getsockname()[1]
            self._ready.set()
            await self._stop.wait()

    async def _handler(self, ws):
        self.connections += 1
        s = {"bytes24k": 0, "chunks": 0, "closed": False, "update": None,
             "auth": ws.request.headers.get("Authorization", "")}
        self.sessions.append(s)
        await ws.send(json.dumps({"type": "session.created", "session": {}}))
        async for raw in ws:
            ev = json.loads(raw)
            t = ev["type"]
            if t == "session.update":
                s["update"] = ev["session"]
                if self.mode == "bad_config":
                    await ws.send(json.dumps({"type": "error", "error": {"code": "invalid_value", "message": "language"}}))
                    continue
                await ws.send(json.dumps({"type": "session.updated", "session": ev["session"]}))
            elif t == "session.input_audio_buffer.append":
                s["bytes24k"] += len(base64.b64decode(ev["audio"]))
                s["chunks"] += 1
                ms = s["bytes24k"] // 48
                if self.mode == "drop":                      # 收到声音就把连接掐掉
                    await ws.close(code=1011)
                    return
                if self.mode == "flap" and s["chunks"] >= self.flap_chunks:      # 出一个字就断
                    await ws.send(json.dumps({"type": "session.input_transcript.delta", "delta": "あ", "elapsed_ms": ms}))
                    await ws.close(code=1011)
                    return
                if self.mode == "drop_first" and self.connections == 1 and s["chunks"] >= 5:
                    await ws.close(code=1011)                # 只掐第一次连接
                    return
                if self.mode == "error_flood":               # 每块声音都回一个普通 error，一个字不出
                    await ws.send(json.dumps({"type": "error", "error": {"code": "rate_limit_exceeded",
                                                                          "message": "slow down"}}))
                    continue
                if self.mode == "quota_event":
                    await ws.send(json.dumps({"type": "error", "error": {"code": "credit_balance_exhausted"}}))
                    continue
                if self.mode == "soft_error" and s["chunks"] == 1:
                    await ws.send(json.dumps({"type": "error", "error": {"code": "weird", "message": "ignore me"}}))
                if s["chunks"] % 2 == 0:
                    await ws.send(json.dumps({"type": "session.input_transcript.delta", "delta": "こんにちは。", "elapsed_ms": ms}))
                    await ws.send(json.dumps({"type": "session.output_audio.delta", "delta": "AAAA"}))
                    await ws.send(json.dumps({"type": "session.output_transcript.delta", "delta": "你好,", "elapsed_ms": ms + 400}))
            elif t == "session.close":
                s["closed"] = True
                if self.mode == "never_closed":              # 不回 session.closed，看客户端会不会卡死
                    continue
                await ws.send(json.dumps({"type": "session.output_transcript.delta", "delta": "再见。", "elapsed_ms": 99000}))
                await ws.send(json.dumps({"type": "session.closed"}))
                return

    def stop(self):
        if self._thread.is_alive():
            self.loop.call_soon_threadsafe(self._stop.set)
            self._thread.join(3)


def rcfg(port, **kw):
    cfg = {"url": f"ws://127.0.0.1:{port}/v1/realtime/translations", "model": "gpt-realtime-translate",
           "transcription_model": "gpt-realtime-whisper", "target_language": "zh", "api_key_env": "X",
           "idle_close_secs": 45.0, "preroll_secs": 1.5, "max_minutes_per_day": 240.0, "price_per_minute": 0.034,
           "connect_timeout": 3.0, "max_failures": 3}
    cfg.update(kw)
    return cfg


class Harness:
    def __init__(self, tmp_path, server, finish_wait=3.0, limit=240.0, **kw):
        self.events = []
        self.meter = UsageMeter(tmp_path / "usage.json", max_minutes_per_day=limit, save_every_secs=1.0)
        self.client = RealtimeClient(rcfg(server.port, **kw), "sk-test-key-123456", self.events.append, self.meter,
                                     finish_wait=finish_wait)
        self.t = 0.0
        self.client.start()

    def feed(self, n, speaking, pace=0.0):
        for _ in range(n):
            self.t += FRAME_SECS
            self.client.feed(FRAME, self.t, speaking)
            if pace:
                time.sleep(pace)

    def skip(self, secs):
        """时间轴往前跳（相当于过了这么久的静音，但不真的等）。"""
        self.t += secs

    def wait(self, pred, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.01)
        return False

    def kinds(self, kind):
        return [e for e in self.events if e["type"] == kind]

    def has(self, kind):
        return bool(self.kinds(kind))


@pytest.fixture
def server(request):
    marker = request.node.get_closest_marker("srv")
    srv = FakeServer(**(marker.kwargs if marker else {}))
    yield srv
    srv.stop()


def test_resampler_length_and_continuity():
    rs = Resampler()
    a = rs(FRAME * 6)
    assert len(a) == len(FRAME) * 6 * 3 // 2            # 16k → 24k：每 2 个点变 3 个
    import numpy as np
    x = (np.sin(np.arange(3200) * 2 * np.pi * 440 / 16000) * 10000).astype("<i2").tobytes()
    rs = Resampler()
    y = np.frombuffer(rs(x[:3200]) + rs(x[3200:]), dtype="<i2").astype(float)
    ref = np.sin((np.arange(len(y)) / 24000 - 1 / 16000) * 2 * np.pi * 440) * 10000
    assert np.abs(y[10:] - ref[10:]).max() < 200          # 分两块喂，接缝处也连得上


def test_normal_session_and_finish(tmp_path, server):
    h = Harness(tmp_path, server)
    h.feed(60, True)
    assert h.wait(lambda: len(h.kinds("delta")) >= 4)
    h.client.finish()
    assert h.wait(lambda: h.has("done"))
    s = server.sessions[0]
    assert s["auth"] == "Bearer sk-test-key-123456"
    assert s["update"] == {"audio": {"input": {"noise_reduction": None, "transcription": {"model": "gpt-realtime-whisper"}},
                                     "output": {"language": "zh"}}}
    assert s["bytes24k"] == 60 * 1024 * 3 // 2 and s["closed"]            # 一帧不少，升到了 24k
    ja = [e for e in h.kinds("delta") if e["k"] == "ja"]
    zh = [e for e in h.kinds("delta") if e["k"] == "zh"]
    assert ja[0]["text"] == "こんにちは。" and zh[0]["text"] == "你好,"
    assert abs(ja[0]["t"] - 12 * FRAME_SECS) < 1e-6                        # 时间 = 会话第一帧的开始时间 + elapsed_ms
    assert zh[-1]["text"] == "再见。"                                       # session.close 之后吐的字也收到了
    assert not h.has("fatal") and not h.client.alive()
    assert abs(h.meter.seconds_today() - 60 * FRAME_SECS) < 1e-6           # 发了多少秒就记多少秒
    assert abs(sum(read_usage(tmp_path / "usage.json").values()) - 60 * FRAME_SECS) < 0.01
    assert [e["state"] for e in h.kinds("state")][:2] == ["connecting", "live"]


def test_silence_does_not_connect_and_preroll_is_resent(tmp_path, server):
    h = Harness(tmp_path, server, preroll_secs=1.5)
    h.feed(300, False)                                   # 约 10 秒没人声
    time.sleep(0.3)
    assert server.connections == 0 and h.meter.seconds_today() == 0       # 没连、没花钱
    h.feed(12, True)
    h.client.finish()
    assert h.wait(lambda: h.has("done"))
    pre = round(1.5 / FRAME_SECS)                        # 47 帧
    # 补发了开口前约 1.5 秒
    assert server.sessions[0]["bytes24k"] == (pre + 12) * 1024 * 3 // 2
    first = h.kinds("delta")[0]
    base = (300 - pre) * FRAME_SECS                      # 会话时间轴的起点 = 补发那段的开头
    assert abs(first["t"] - (base + 12 * FRAME_SECS)) < 1e-6


def test_idle_close_then_reconnect(tmp_path, server):
    h = Harness(tmp_path, server, idle_close_secs=5.0, preroll_secs=0.5)
    h.feed(30, True)
    assert h.wait(lambda: server.sessions and server.sessions[0]["chunks"] >= 5)
    h.feed(100, False)                                   # 3.2 秒没人声：还不够
    time.sleep(0.3)
    assert not server.sessions[0]["closed"]
    h.feed(80, False)                                    # 累计 5.76 秒：该断了
    assert h.wait(lambda: server.sessions[0]["closed"])
    assert h.wait(lambda: h.client.state == "standby")
    sent_before = h.meter.seconds_today()
    h.feed(200, False)                                   # 待命时的静音不发、不计费
    time.sleep(0.3)
    assert server.connections == 1 and h.meter.seconds_today() == sent_before
    h.feed(30, True)                                     # 又有人说话：自动重连
    pre = round(0.5 / FRAME_SECS)
    # 重连后先补发了句首前的那一小段（30 帧人声 + 16 帧补发 = 46 帧，按 6 帧一块发出 42 帧）
    assert h.wait(lambda: server.connections == 2 and server.sessions[1]["bytes24k"] >= (pre + 24) * 1024 * 3 // 2)
    h.client.close(0.5)
    assert not h.has("fatal") and h.client.sessions == 2


@pytest.mark.srv(status=401)
def test_auth_rejected_is_fatal(tmp_path, server):
    h = Harness(tmp_path, server)
    h.feed(10, True)
    assert h.wait(lambda: h.has("done"))
    assert h.kinds("fatal")[0]["reason"] == "auth" and server.connections == 0
    assert "sk-test" not in json.dumps(h.events)


@pytest.mark.srv(status=429)
def test_quota_rejected_at_handshake_is_fatal(tmp_path, server):
    h = Harness(tmp_path, server)
    h.feed(10, True)
    assert h.wait(lambda: h.has("done"))
    assert h.kinds("fatal")[0]["reason"] == "quota"


@pytest.mark.srv(mode="quota_event")
def test_quota_error_event_is_fatal(tmp_path, server):
    h = Harness(tmp_path, server)
    h.feed(30, True)
    assert h.wait(lambda: h.has("done"))
    assert h.kinds("fatal")[0]["reason"] == "quota" and server.connections == 1


@pytest.mark.srv(mode="bad_config")
def test_config_rejected_is_fatal(tmp_path, server):
    h = Harness(tmp_path, server)
    h.feed(30, True)
    assert h.wait(lambda: h.has("done"))
    assert h.kinds("fatal")[0]["reason"] == "config" and h.meter.seconds_today() == 0     # 一点声音都没发


@pytest.mark.srv(mode="soft_error")
def test_ordinary_error_event_does_not_stop(tmp_path, server):
    h = Harness(tmp_path, server)
    h.feed(30, True)
    assert h.wait(lambda: len(h.kinds("delta")) >= 2)
    h.client.close(0.5)
    assert not h.has("fatal") and server.connections == 1


@pytest.mark.srv(mode="drop")
def test_three_disconnects_in_a_row_is_fatal(tmp_path, server):
    h = Harness(tmp_path, server)
    h.feed(400, True, pace=0.005)                        # 一直有人说话，服务器一收到声音就掐线
    assert h.wait(lambda: h.has("done"), timeout=10)
    assert h.kinds("fatal")[0]["reason"] == "disconnected"
    assert server.connections == 3 and h.has("state") and "retry" in [e["state"] for e in h.kinds("state")]


def test_connection_refused_three_times_is_fatal(tmp_path, server):
    port = server.port
    server.stop()                                        # 没人在听这个端口了
    server.port = port
    h = Harness(tmp_path, server)
    h.feed(10, True)
    assert h.wait(lambda: h.has("done"), timeout=10)
    assert h.kinds("fatal")[0]["reason"] == "disconnected"


def test_daily_limit_stops_sending(tmp_path, server):
    (tmp_path / "usage.json").write_text(json.dumps({__import__("datetime").date.today().isoformat(): 58.0}))
    h = Harness(tmp_path, server, limit=1.0)             # 上限 1 分钟，已经用了 58 秒
    h.feed(200, True)                                    # 6.4 秒
    assert h.wait(lambda: h.has("done"))
    assert h.kinds("fatal")[0]["reason"] == "daily_limit"
    assert 60.0 <= h.meter.seconds_today() < 60.3        # 到线就停，没有多发
    assert server.sessions[0]["closed"]                  # 是正常关的会话


def test_already_over_limit_never_connects(tmp_path, server):
    (tmp_path / "usage.json").write_text(json.dumps({__import__("datetime").date.today().isoformat(): 61.0}))
    h = Harness(tmp_path, server, limit=1.0)
    h.feed(10, True)
    assert h.wait(lambda: h.has("done"))
    assert h.kinds("fatal")[0]["reason"] == "daily_limit" and server.connections == 0


@pytest.mark.srv(mode="never_closed")
def test_finish_and_close_do_not_hang_without_session_closed(tmp_path, server):
    h = Harness(tmp_path, server, finish_wait=0.5)
    h.feed(30, True)
    assert h.wait(lambda: server.sessions and server.sessions[0]["chunks"] >= 5)
    t0 = time.monotonic()
    h.client.finish()
    assert h.wait(lambda: h.has("done"), timeout=3) and time.monotonic() - t0 < 2.0
    h2 = Harness(tmp_path, server)
    h2.feed(30, True)
    assert h2.wait(lambda: len(server.sessions) == 2 and server.sessions[1]["chunks"] >= 5)
    t0 = time.monotonic()
    h2.client.close(0.3)
    assert time.monotonic() - t0 < 1.5 and not h2.client.alive()
    h2.client.feed(FRAME, 1.0, True)                     # 关了以后再喂也不报错
    h2.client.close(0.3)


def test_close_while_standby_is_instant(tmp_path, server):
    h = Harness(tmp_path, server)
    h.feed(10, False)
    t0 = time.monotonic()
    h.client.close(0.5)
    assert time.monotonic() - t0 < 0.5 and not h.client.alive() and h.has("done")


def test_probe(server):
    assert probe(rcfg(server.port), "k") == (True, "", "")
    assert server.sessions[0]["bytes24k"] == 0 and server.sessions[0]["closed"]      # 只握手，没发声音
    server.status = 401
    assert probe(rcfg(server.port), "k")[:2] == (False, "auth")
    server.status = 429
    assert probe(rcfg(server.port), "k")[:2] == (False, "quota")
    server.status, server.mode = None, "bad_config"
    assert probe(rcfg(server.port), "k")[:2] == (False, "config")
    server.stop()
    assert probe(rcfg(server.port, connect_timeout=1.0), "k")[:2] == (False, "disconnected")


def test_classify_and_scrub():
    assert classify_error_event({"code": "credit_balance_exhausted"}) == "quota"
    assert classify_error_event({"type": "insufficient_quota"}) == "quota"
    assert classify_error_event({"code": "invalid_api_key"}) == "auth"
    assert classify_error_event({"code": "something_else"}) is None
    assert "abcd1234" not in scrub("Incorrect API key provided: sk-proj-abcd1234efgh")


def test_transient_error_before_ready_is_not_config():
    assert classify_error_event({"code": "server_error", "message": "try again"}, before_ready=True) is None
    assert classify_error_event({"code": "invalid_value", "message": "language"}, before_ready=True) == "config"


# ---------------------------------------------------------------- 复查后补的：防「一直花钱不出字」
@pytest.mark.srv(mode="flap")
def test_one_word_then_drop_still_counts_as_failure(tmp_path, server):
    """M1：服务器每次都「出一个字就断」。以前出过字就把失败次数清零，会永远每 0.5 秒重连一次。"""
    h = Harness(tmp_path, server)
    h.feed(600, True, pace=0.005)
    assert h.wait(lambda: h.has("done"), timeout=10)
    assert h.kinds("fatal")[0]["reason"] == "disconnected"
    assert server.connections == 3 and len(h.kinds("delta")) >= 1          # 出过字，但照样数到 3 次就停


@pytest.mark.srv(mode="flap")
def test_sessions_per_minute_cap(tmp_path, server, monkeypatch):
    """M1：每次会话都「够格清零失败次数」然后被断开，失败次数永远到不了 3——靠 60 秒内的会话数上限兜住。"""
    monkeypatch.setattr(rt_client, "HEALTHY_SENT_SECS", 0.5)
    server.flap_chunks = 5                                # 每次会话发约 1 秒声音、出一个字，然后被断开
    h = Harness(tmp_path, server, max_sessions_per_minute=4, idle_close_secs=45.0)
    assert h.client.max_sessions_per_minute == 4
    h.feed(1500, True, pace=0.004)
    assert h.wait(lambda: h.has("done"), timeout=12)
    fatal = h.kinds("fatal")[0]
    assert fatal["reason"] == "disconnected" and "4 次会话" in fatal["detail"]
    assert server.connections == 4                        # 第 5 次没有去连


def test_session_cap_does_not_hit_normal_idle_reconnects(tmp_path, server):
    """M1：正常的「空闲断开 → 有人声再连」不算故障。idle_close_secs 调小时上限跟着放宽。"""
    assert RealtimeClient(rcfg(1, idle_close_secs=45.0), "", lambda e: None, None).max_sessions_per_minute == 6
    assert RealtimeClient(rcfg(1, idle_close_secs=0.0), "", lambda e: None, None).max_sessions_per_minute == 6
    h = Harness(tmp_path, server, idle_close_secs=5.0, preroll_secs=0.5, max_sessions_per_minute=2)
    assert h.client.max_sessions_per_minute == 15         # 60 / 5 + 3
    for i in range(1, 9):                                 # 8 轮：说话 → 静 6 秒（时间轴跳过去）→ 断开
        h.feed(30, True)
        assert h.wait(lambda: server.connections == i and server.sessions[-1]["chunks"] >= 4)
        h.skip(6.0)
        h.feed(2, False)
        assert h.wait(lambda: server.sessions[-1]["closed"] and h.client.state == "standby")
    h.client.close(0.3)
    assert not h.has("fatal") and h.client.sessions == 8


@pytest.mark.srv(mode="error_flood")
def test_error_flood_without_words_is_fatal_and_log_is_rate_limited(tmp_path, server, caplog):
    """M2：服务器一直回普通 error、一个字不出。以前照发照记账；现在连续 5 个就停，警告日志也不刷屏。"""
    caplog.set_level("WARNING", logger="livesubs.rt")
    h = Harness(tmp_path, server)
    h.feed(600, True, pace=0.003)
    assert h.wait(lambda: h.has("done"), timeout=8)
    fatal = h.kinds("fatal")[0]
    assert fatal["reason"] == "disconnected" and "连续报错 5 次" in fatal["detail"]
    assert server.connections == 1 and not h.kinds("delta")
    assert h.meter.seconds_today() < 15                   # 很快就停了，没有一直发
    assert len([r for r in caplog.records if "没断开，继续" in r.getMessage()]) == 1     # 4 个 error 只记了 1 条


@pytest.mark.srv(mode="soft_error")
def test_soft_error_count_resets_when_words_come(tmp_path, server):
    h = Harness(tmp_path, server, max_soft_errors=2)
    h.feed(30, True)
    assert h.wait(lambda: len(h.kinds("delta")) >= 2)
    assert h.client._soft_errors == 0                     # 出过字：重新数
    h.client.close(0.5)
    assert not h.has("fatal")


@pytest.mark.srv(mode="drop_first")
def test_reconnect_after_drop_does_not_send_stale_silence(tmp_path, server):
    """L1：被断开时已经很久没人说话了 → 不重连、回待命，攒着的静音不发；只留 preroll。"""
    h = Harness(tmp_path, server, idle_close_secs=2.0, preroll_secs=0.5)
    h.feed(30, True)
    assert h.wait(lambda: "retry" in [e["state"] for e in h.kinds("state")])      # 被掐线了，0.5 秒后要重连
    h.skip(3.0)                                           # 这期间一直没人声（时间轴跳过 3 秒）
    h.feed(120, False)
    assert h.wait(lambda: h.client.state == "standby", timeout=3)
    sent = h.meter.seconds_today()
    h.feed(100, False)
    time.sleep(0.4)
    pre = round(0.5 / FRAME_SECS)
    assert server.connections == 1 and h.meter.seconds_today() == sent and len(h.client._pending) <= pre
    h.feed(12, True)                                      # 又有人说话：照常连上，只补发 preroll + 这段人声
    h.client.finish()
    assert h.wait(lambda: h.has("done"))
    assert server.connections == 2 and server.sessions[1]["bytes24k"] == (pre + 12) * 1024 * 3 // 2
    assert not h.has("fatal")


@pytest.mark.srv(mode="drop_first")
def test_reconnect_after_drop_keeps_going_while_people_talk(tmp_path, server):
    """L1 的反面：断线时还有人在说话 → 照常重连，攒着的声音补发。"""
    h = Harness(tmp_path, server, idle_close_secs=2.0)
    h.feed(200, True, pace=0.004)
    assert h.wait(lambda: server.connections == 2 and server.sessions[1]["chunks"] >= 5, timeout=5)
    h.client.close(0.3)
    assert not h.has("fatal")


def test_stalled_audio_source_closes_session(tmp_path, server, monkeypatch):
    """L3：声音源自己停了（没有帧进来），按帧算的空闲计时不会走——按真实时间兜底关会话。"""
    monkeypatch.setattr(rt_client, "STALL_CLOSE_SECS", 0.6)
    h = Harness(tmp_path, server)
    h.feed(30, True)
    assert h.wait(lambda: server.sessions and server.sessions[0]["chunks"] >= 5)
    assert h.wait(lambda: server.sessions[0]["closed"] and h.client.state == "standby", timeout=3)
    h.feed(12, True)                                      # 声音回来了：照常重连
    assert h.wait(lambda: server.connections == 2)
    h.client.close(0.3)
    assert not h.has("fatal")


def test_broken_usage_file_never_connects(tmp_path, server):
    """M3：账本文件坏了 → 不知道今天用了多少 → 不连、不发，并说清楚文件在哪。"""
    (tmp_path / "usage.json").write_text("{oops")
    h = Harness(tmp_path, server)
    h.feed(10, True)
    assert h.wait(lambda: h.has("done"))
    fatal = h.kinds("fatal")[0]
    assert fatal["reason"] == "usage_broken" and str(tmp_path / "usage.json") in fatal["detail"]
    assert server.connections == 0


def test_scrub_replaces_the_real_key_literally():
    """L7：不是 sk- 开头的 key 也要打码；空 key 不出错。"""
    key = "proj_Zq9XyLmN0pQrStUv"
    rt_client.register_secret(key)
    rt_client.register_secret("")
    rt_client.register_secret(None)
    rt_client.register_secret("k")                        # 太短的不记：不然会把正文里的字母全换掉
    try:
        assert key not in scrub(f"401 bad header: Bearer {key} rejected") and "rejected" in scrub(f"{key} rejected")
        assert scrub("ok kk") == "ok kk"
        assert key not in scrub("x" * 390 + key)          # 先打码再截断：截断处不留半截 key
    finally:
        rt_client._SECRETS.discard(key)
    assert scrub("") == "" and scrub(None) == "None"
