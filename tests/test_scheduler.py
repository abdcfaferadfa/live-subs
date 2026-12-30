import threading
import time

from livesubs.translate.backend import TranslateError
from livesubs.translate.scheduler import Scheduler


def zh(ja):
    """假译文：只留汉字和数字（不能带假名，否则会被护栏拦下）。"""
    return "译" + "".join(c for c in ja if c.isdigit() or "\u4e00" <= c <= "\u9fff")


class FakeBackend:
    def __init__(self, name, style="hymt_stream", delay=0.0, is_local=True, reply=None):
        self.name = name
        self.style = style
        self.delay = delay
        self.is_local = is_local
        self.context_sentences = 4
        self.reply = reply or zh
        self.fail = None              # 设成 TranslateError 的 kind 就会失败
        self.calls = []
        self.started = threading.Event()

    def stream(self, messages, on_delta=None, cancel=None, timeout_scale=1.0):
        content = messages[-1]["content"]
        self.calls.append(content)
        self.started.set()
        end = time.monotonic() + self.delay
        while time.monotonic() < end:
            if cancel is not None and cancel.flag.is_set():
                raise TranslateError("cancelled")
            time.sleep(0.005)
        if self.fail:
            raise TranslateError(self.fail, "boom")
        ja = content.rsplit("\n", 1)[-1]
        text = self.reply(ja) if callable(self.reply) else self.reply
        if on_delta:
            on_delta(text)
        return text, {"first_s": self.delay, "total_s": self.delay}


class Manager:
    def __init__(self):
        self.log = []
        self.down = set()             # 没开着的本地模型
        self.ensure_delay = 0.0

    def ensure(self, name):
        self.log.append(("ensure", name))
        time.sleep(self.ensure_delay)
        self.down.discard(name)
        return True

    def available(self, name):
        return name not in self.down

    def restart(self, name):
        self.log.append(("restart", name))
        return True

    def stop(self, name):
        self.log.append(("stop", name))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


LOCAL = {"final": "sr", "draft": "sr"}                        # 默认档：定稿和半句都是 1.8B 小模型
TWO = {"final": "main", "draft": "sr"}                        # 定稿和半句是两个后端（GPT 档、自己加的档位是这种）
GPT = {"final": "openai", "draft": "sr", "fallback": "sr"}    # 内置的 GPT 档


def two(**main_kw):
    return {"main": FakeBackend("main", style="generic", **main_kw), "sr": FakeBackend("sr")}


def setup(profile=None, **kw):
    backends = kw.pop("backends", None) or {"sr": FakeBackend("sr")}
    events = []
    mgr = Manager()
    s = Scheduler(backends, profile or LOCAL, events.append, manager=mgr, **kw)
    return s, backends, events, mgr


def finals(events):
    return [e for e in events if e["type"] == "zh" and e["final"]]


def test_final_in_order_with_context():
    s, b, ev, _ = setup()
    s.submit_final(1, "一句目です。")
    s.submit_final(2, "二句目です。")
    assert s.wait_idle(2)
    f = finals(ev)
    assert [(e["id"], e["text"], e["status"], e["backend"]) for e in f] == [
        (1, "译一句目", "ok", "sr"), (2, "译二句目", "ok", "sr")]
    assert "前文上下文" not in b["sr"].calls[0]                           # 第一句没有上文
    assert "前文上下文：\n一句目です。\n\n状态：本句结束" in b["sr"].calls[1]   # 第二句带上文
    s.stop()


def test_draft_conditions_and_prev_version():
    s, b, ev, _ = setup()
    assert not s.request_draft(1, "短い")                      # 不到 6 个字
    assert s.request_draft(1, "今日はいい天気")
    assert s.wait_idle(2)
    assert not s.request_draft(1, "今日はいい天気です")         # 只多了 2 个字
    assert s.request_draft(1, "今日はいい天気ですね、散歩に")
    assert s.wait_idle(2)
    drafts = [e for e in ev if e.get("draft")]
    assert len(drafts) == 2 and not drafts[0]["final"]
    assert "状态：进行中" in b["sr"].calls[0] and "上一版译文：\n" not in b["sr"].calls[0]
    assert "上一版译文：\n译今日天気\n\n" in b["sr"].calls[1]
    s.stop()


def test_final_preempts_running_draft():
    backends = {"main": FakeBackend("main", style="generic"), "sr": FakeBackend("sr", delay=1.0)}
    s, b, ev, _ = setup(profile=TWO, backends=backends)
    assert s.request_draft(1, "今日はいい天気ですね")
    assert b["sr"].started.wait(1)
    t0 = time.monotonic()
    s.submit_final(1, "今日はいい天気ですね。")
    assert s.wait_idle(2)
    assert time.monotonic() - t0 < 0.5                         # 没有等那 1 秒的半句
    assert [e for e in ev if e.get("draft")] == []
    assert finals(ev)[0]["backend"] == "main"
    assert s.stats["draft_cancelled"] == 1
    s.stop()


def test_no_draft_while_finals_waiting():
    s, b, ev, _ = setup(profile=TWO, backends=two(delay=0.3))
    s.submit_final(1, "一句目です。")
    s.submit_final(2, "二句目です。")
    assert not s.request_draft(3, "三句目を話している途中")
    assert s.wait_idle(3)
    assert b["sr"].calls == []
    s.stop()


def test_backlog_skip_after_12s():
    clock = Clock()
    s, b, ev, _ = setup(backends={"sr": FakeBackend("sr", delay=0.2)}, clock=clock)
    s.submit_final(1, "一句目です。")
    s.submit_final(2, "二句目です。")
    assert b["sr"].started.wait(1)
    clock.t += 13                                              # 第 2 句排队期间过了 13 秒
    assert s.wait_idle(3)
    f = finals(ev)
    assert f[0]["status"] == "ok" and f[1]["status"] == "skipped_backlog" and f[1]["text"] == ""
    assert len(b["sr"].calls) == 1
    s.stop()


def test_fast_mode_never_skips_or_drafts():
    clock = Clock()
    s, b, ev, _ = setup(backends={"sr": FakeBackend("sr", delay=0.1)}, clock=clock, fast=True)
    s.submit_final(1, "一句目です。")
    s.submit_final(2, "二句目です。")
    clock.t += 100
    assert not s.request_draft(3, "今日はいい天気ですね")
    assert s.wait_idle(3)
    assert [e["status"] for e in finals(ev)] == ["ok", "ok"]
    s.stop()


def test_guard_retry_without_context():
    n = {"i": 0}

    def reply(ja):
        n["i"] += 1
        return "译文\n【背景信息】乱吐" if n["i"] == 2 else zh(ja)
    s, b, ev, _ = setup(backends={"sr": FakeBackend("sr", reply=reply)})
    s.submit_final(1, "一句目です。")
    s.submit_final(2, "二句目です。")
    assert s.wait_idle(2)
    f = finals(ev)
    assert f[1]["text"] == "译二句目" and f[1]["retried"] is True and f[1]["status"] == "ok"
    assert "前文上下文" in b["sr"].calls[1] and "前文上下文" not in b["sr"].calls[2]   # 重翻不带上文
    assert s.stats["retries"] == 1
    s.stop()


def test_guard_gives_up_after_one_retry():
    s, b, ev, _ = setup(backends={"sr": FakeBackend("sr", reply="これは日本語のまま")})
    s.submit_final(1, "一句目です。")
    assert s.wait_idle(2)
    f = finals(ev)[0]
    assert f["text"] == "" and f["status"] == "guard_empty"
    assert len(b["sr"].calls) == 2                             # 每句最多重翻 1 次
    s.stop()


def test_gpt_failure_falls_back_then_switches_and_recovers():
    # 回退是另外一个本地模型（自己加档位时可以这么配）：用的时候才开，用完关掉
    clock = Clock()
    gpt = FakeBackend("openai", style="generic", is_local=False)
    backends = {"openai": gpt, "sr": FakeBackend("sr"), "big": FakeBackend("big", style="generic")}
    s, b, ev, mgr = setup(profile={"final": "openai", "draft": "sr", "fallback": "big"}, backends=backends,
                          clock=clock)
    gpt.fail = "first_token_timeout"
    for i in (1, 2):
        s.submit_final(i, f"{i}句目です。")
    assert s.wait_idle(2)
    assert [e["backend"] for e in finals(ev)] == ["sr", "sr"]   # 前两次失败：这一句用小模型顶
    assert not s.degraded and mgr.log == []
    notices = [e for e in ev if e["type"] == "notice"]
    assert len(notices) == 1 and "GPT 连不上" in notices[0]["text"]   # 只提示一次
    mgr.down.add("big")
    mgr.ensure_delay = 0.3
    s.submit_final(3, "3句目です。")
    assert s.wait_idle(2)
    # 连续 3 句失败：在后台启动回退模型；它加载的这会儿，这一句不干等，先让小模型顶
    assert finals(ev)[2]["backend"] == "sr" and not s.degraded
    end = time.monotonic() + 2
    while not s.degraded and time.monotonic() < end:
        time.sleep(0.01)
    assert s.degraded and mgr.log.count(("ensure", "big")) == 1
    n_gpt = len(gpt.calls)
    s.submit_final(4, "4句目です。")
    assert s.wait_idle(2)
    assert finals(ev)[3]["backend"] == "big" and len(gpt.calls) == n_gpt   # 60 秒内不再去碰 GPT
    clock.t += 61
    gpt.fail = None
    s.submit_final(5, "5句目です。")
    assert s.wait_idle(2)
    assert finals(ev)[4]["backend"] == "openai" and not s.degraded   # 探测通了：切回去
    assert ("stop", "big") in mgr.log
    s.stop()


def test_builtin_gpt_profile_falls_back_to_small_model_and_keeps_it_running():
    # 内置 GPT 档：回退就是出半句的那个小模型。GPT 恢复后不能把它关掉
    clock = Clock()
    gpt = FakeBackend("openai", style="generic", is_local=False)
    s, b, ev, mgr = setup(profile=GPT, backends={"openai": gpt, "sr": FakeBackend("sr")}, clock=clock)
    gpt.fail = "connect"
    for i in (1, 2, 3):
        s.submit_final(i, f"{i}句目です。")
    assert s.wait_idle(2)
    assert [e["backend"] for e in finals(ev)] == ["sr", "sr", "sr"]
    end = time.monotonic() + 2
    while not s.degraded and time.monotonic() < end:
        time.sleep(0.01)
    assert s.degraded
    n_gpt = len(gpt.calls)
    s.submit_final(4, "4句目です。")
    assert s.wait_idle(2)
    assert finals(ev)[3]["backend"] == "sr" and len(gpt.calls) == n_gpt     # 60 秒内不再去碰 GPT
    clock.t += 61
    gpt.fail = None
    s.submit_final(5, "5句目です。")
    assert s.wait_idle(2)
    assert finals(ev)[4]["backend"] == "openai" and not s.degraded
    assert not [x for x in mgr.log if x[0] == "stop"]                        # 小模型还开着
    assert s.request_draft(6, "今日はいい天気ですね")                          # 半句照常出
    assert s.wait_idle(2)
    s.stop()


def test_gpt_http_error_says_params():
    gpt = FakeBackend("openai", style="generic", is_local=False)
    gpt.fail = "http"
    s, b, ev, _ = setup(profile=GPT, backends={"openai": gpt, "sr": FakeBackend("sr")})
    s.submit_final(1, "一句目です。")
    assert s.wait_idle(2)
    assert [e["text"] for e in ev if e["type"] == "notice"] == ["GPT 参数不对，看日志"]
    s.stop()


def test_local_crash_restarts_and_uses_small_model():
    backends = two()
    backends["main"].fail = "connect"
    s, b, ev, mgr = setup(profile=TWO, backends=backends)
    mgr.down.add("main")
    s.submit_final(1, "一句目です。")
    assert s.wait_idle(2)
    time.sleep(0.05)
    assert ("restart", "main") in mgr.log
    assert finals(ev)[0]["backend"] == "sr" and finals(ev)[0]["status"] == "ok"
    backends["sr"].fail = "connect"
    s.submit_final(2, "二句目です。")
    assert s.wait_idle(2)
    assert finals(ev)[1]["text"] == "" and finals(ev)[1]["status"] == "error:connect"   # 都不行：只显示日语
    s.stop()


def test_slow_translations_pause_drafts():
    clock = Clock()
    s, b, ev, _ = setup(clock=clock)
    for i in range(1, 6):
        s.submit_final(i, f"{i}句目の文章です。", t_speech_end=clock.t - 4.0)   # 每句都晚了 4 秒
        assert s.wait_idle(2)
    assert any(e["type"] == "notice" and "先不出半句" in e["text"] for e in ev)
    assert not s.request_draft(9, "今日はいい天気ですね")
    clock.t += 61
    assert s.request_draft(9, "今日はいい天気ですね")
    assert s.wait_idle(2)
    s.stop()


def test_context_window_expires():
    clock = Clock()
    s, b, ev, _ = setup(clock=clock)
    s.submit_final(1, "一句目です。")
    assert s.wait_idle(2)
    clock.t += 5
    s.submit_final(2, "二句目です。")
    assert s.wait_idle(2)
    clock.t += 100                                             # 超过 90 秒：换话题了，不带上文
    s.submit_final(3, "三句目です。")
    assert s.wait_idle(2)
    assert "前文上下文：\n一句目です。" in b["sr"].calls[1]
    assert "前文上下文" not in b["sr"].calls[2]
    s.stop()


def test_final_uses_stream_prompt_without_prev():
    s, b, ev, _ = setup()
    assert s.request_draft(1, "今日はいい天気ですね")
    assert s.wait_idle(2)
    s.submit_final(1, "今日はいい天気ですね。")
    assert s.wait_idle(2)
    last = b["sr"].calls[-1]
    assert "状态：本句结束" in last and "上一版译文：\n" not in last
    s.stop()


def test_gpt_failure_uses_small_model_even_when_drafts_are_off():
    gpt = FakeBackend("openai", style="generic", is_local=False)
    gpt.fail = "connect"
    s, b, ev, _ = setup(profile=GPT, backends={"openai": gpt, "sr": FakeBackend("sr")}, draft_enabled=False)
    s.submit_final(1, "一句目です。")
    assert s.wait_idle(2)
    assert finals(ev)[0]["backend"] == "sr" and finals(ev)[0]["status"] == "ok"
    assert not s.request_draft(2, "今日はいい天気ですね")
    s.stop()


def test_other_language_threshold_prompt_and_echo():
    from livesubs.lang import resolve
    out = []
    src = "We really need to talk about this."
    b = FakeBackend("sr", reply=lambda s: src)                  # 模型没翻，原样吐回来
    s = Scheduler({"sr": b}, {"final": "sr", "draft": "sr"}, emit=out.append, lang=resolve("en"))
    try:
        assert not s.request_draft(1, "I think so")             # 10 个字母只算 5 个字
        s.submit_final(2, src)
        assert s.wait_idle(3)
        fin = [e for e in out if e.get("final")]
        assert fin[-1]["text"] == "" and fin[-1]["status"] == "guard_empty" and s.stats["retries"] == 1
        out.clear()
        assert s.request_draft(3, src) and s.wait_idle(3)
        assert not [e for e in out if e.get("draft")]           # 半句也不能把英文当译文放上去
    finally:
        s.stop()


def test_japanese_echo_is_still_allowed():
    out = []
    src = "We are the champions!"
    s = Scheduler({"sr": FakeBackend("sr", reply=lambda _: src)}, {"final": "sr", "draft": "sr"}, emit=out.append)
    try:
        s.submit_final(1, src)
        assert s.wait_idle(3) and [e for e in out if e.get("final")][-1]["text"] == src
    finally:
        s.stop()


def test_half_translated_draft_without_chinese_is_hidden():
    from livesubs.lang import resolve
    out = []
    b = FakeBackend("sr", reply=lambda s: "Hello everyone and welcome")
    s = Scheduler({"sr": b}, {"final": "sr", "draft": "sr"}, emit=out.append, lang=resolve("en"))
    try:
        assert s.request_draft(1, "Hello everyone and welcome back to the show") and s.wait_idle(3)
        assert not [e for e in out if e.get("text")]
    finally:
        s.stop()
