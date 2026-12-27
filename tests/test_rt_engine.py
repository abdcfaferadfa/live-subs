"""engine 里 realtime 档的接线：退回普通链路的触发和切换（不起真的模型、不连网）。"""
import time

import pytest

from livesubs import config, engine


class FakeOverlay:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((name, a))


class FakeRtp:
    entry_id = 99
    done = False

    def __init__(self):
        self.log = []

    def stop(self, wait=0):
        self.log.append("stop")

    def flush(self):
        self.log.append("flush")

    def stats(self):
        return {"sessions": 1}

    def on_event(self, ev):
        self.log.append(ev["type"])


@pytest.fixture
def eng(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESUBS_HOME_OVERRIDE", str(tmp_path))
    cfg = config.merge({"profile": "realtime"})
    e = engine.Engine(cfg, {"file": "x.wav"})
    e.overlay = FakeOverlay()
    e.started = []
    monkeypatch.setattr(e, "start_backends", lambda: e.started.append("backends"))
    monkeypatch.setattr(e, "_start_classic", lambda: e.started.append("classic"))
    return e


def pump(e, kind, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            ev = e.q.get(timeout=0.05)
        except Exception:
            continue
        e.handle(ev)
        if ev[0] == kind:
            return True
    return False


def test_realtime_profile_selects_rt_mode(eng):
    assert eng.rt_mode and eng.profile == {"final": "openai", "draft": "sr", "fallback": "sr"}
    assert not engine.Engine(config.merge({"profile": "gpt"}), {"file": "x.wav"}).rt_mode


def test_fatal_event_falls_back_to_gpt_chain(eng):
    rtp = eng.rtp = FakeRtp()
    eng.n = 1000
    eng.eof_wall = time.monotonic()
    eng.on_rt(rtp, {"type": "delta", "k": "ja", "text": "あ", "t": 1.0})
    assert rtp.log == ["delta"]
    eng.on_rt(rtp, {"type": "fatal", "reason": "disconnected", "detail": "boom"})
    assert rtp.log == ["delta", "stop", "flush"] and eng.rtp is None and eng.rt_mode      # 还在切换的半路上
    assert ("drop", (99,)) in eng.overlay.calls
    notices = [a for name, a in eng.overlay.calls if name == "status"]
    assert len(notices) == 1 and "实时同传不可用" in notices[0][0] and "GPT" in notices[0][0]
    assert not eng.finished()                                   # 切换没做完，不能当成结束
    assert pump(eng, "rt_fb")
    assert eng.started == ["backends", "classic"] and not eng.rt_mode
    assert eng.profile["final"] == "openai" and eng.rt_fallback == "disconnected"
    assert eng.seg.n == 1000                                    # 时间轴接着走
    # 旧会话晚到的事件不能再动字幕条
    eng.on_rt(rtp, {"type": "fatal", "reason": "quota"})
    eng.on_rt(rtp, {"type": "delta", "k": "zh", "text": "x", "t": 2.0})
    assert rtp.log == ["delta", "stop", "flush"] and len([1 for n, _ in eng.overlay.calls if n == "status"]) == 1


@pytest.mark.parametrize("reason", ["auth", "quota"])
def test_key_or_quota_problem_falls_back_to_local_model(eng, reason):
    rtp = eng.rtp = FakeRtp()
    eng.on_rt(rtp, {"type": "fatal", "reason": reason})
    assert eng.profile == {"final": "sr", "draft": "sr"}        # GPT 一样用不了：直接本地小模型
    assert "本地小模型" in eng.warnings["realtime"]
    assert pump(eng, "rt_fb") and not eng.rt_mode


def test_daily_limit_at_startup_skips_realtime(eng, monkeypatch, tmp_path):
    import datetime as dt
    import json
    from livesubs import paths, rt_client
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(paths, "RT_USAGE_FILE", tmp_path / "usage.json")
    (tmp_path / "usage.json").write_text(json.dumps({dt.date.today().isoformat(): 240 * 60.0}))
    monkeypatch.setattr(rt_client, "probe", lambda *a: pytest.fail("到上限了就不该再去连"))
    eng._rt_precheck()
    assert eng.rt_fallback == "daily_limit" and eng.profile["final"] == "openai"


def test_startup_probe_failure_and_success(eng, monkeypatch, tmp_path):
    from livesubs import paths, rt_client
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(paths, "RT_USAGE_FILE", tmp_path / "usage.json")
    calls = []
    monkeypatch.setattr(rt_client, "probe", lambda r, k: (calls.append(1), (True, "", ""))[1])
    assert eng._rt_precheck() == "k" and eng.rt_fallback is None and len(calls) == 1
    monkeypatch.setattr(rt_client, "probe", lambda r, k: (calls.append(1), (False, "disconnected", "timeout"))[1])
    eng._rt_precheck()
    assert eng.rt_fallback == "disconnected" and len(calls) == 3          # 连不上会再试一次
    assert "实时同传不可用" in eng._rt_notice


def test_no_key_is_a_clear_error(eng, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    from livesubs import paths
    monkeypatch.setattr(paths, "OPENAI_ENV", paths.CONFIG_DIR / "nope.env")
    with pytest.raises(RuntimeError, match="API key"):
        eng._rt_precheck()


def test_fallback_load_failure_stops_engine(eng, monkeypatch):
    rtp = eng.rtp = FakeRtp()
    monkeypatch.setattr(eng, "start_backends", lambda: (_ for _ in ()).throw(RuntimeError("模型没起来")))
    eng.on_rt(rtp, {"type": "fatal", "reason": "disconnected"})
    with pytest.raises(RuntimeError, match="模型没起来"):
        pump(eng, "rt_fb")


def test_broken_usage_file_at_startup_tells_user_where_and_how(eng, monkeypatch, tmp_path):
    from livesubs import paths, rt_client
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(paths, "RT_USAGE_FILE", tmp_path / "usage.json")
    (tmp_path / "usage.json").write_text("{oops")
    monkeypatch.setattr(rt_client, "probe", lambda *a: pytest.fail("账本坏了就不该去连"))
    eng._rt_precheck()
    assert eng.rt_fallback == "usage_broken"
    w = eng.warnings["realtime"]
    assert "损坏" in w and str(tmp_path / "usage.json") in w and "删掉" in w
    assert (tmp_path / "usage.json").read_text() == "{oops"            # 没有悄悄清零


def test_missing_websockets_is_a_clear_error_not_a_silent_fallback(eng, monkeypatch, tmp_path):
    import sys
    from livesubs import doctor, paths, rt_client
    assert doctor.websockets_problem() is None
    monkeypatch.setitem(sys.modules, "websockets", None)               # import websockets 会失败
    msg = doctor.websockets_problem()
    assert "websockets" in msg and "install.sh" in msg
    monkeypatch.setattr(doctor, "asr_pack_installed", lambda locale: True)
    cfg = config.merge({"profile": "realtime"})
    errors, _ = doctor.preflight(cfg, file_mode=True, no_overlay=True, check_ports=False)
    assert msg in errors
    errors, _ = doctor.preflight(config.merge({"profile": "gpt"}), file_mode=True, no_overlay=True, check_ports=False)
    assert msg not in errors                                           # 别的档位不需要这个包
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(paths, "RT_USAGE_FILE", tmp_path / "usage.json")
    monkeypatch.setattr(rt_client, "probe", lambda *a: pytest.fail("缺包就不该去连"))
    with pytest.raises(RuntimeError, match="install.sh"):
        eng._rt_precheck()
    assert eng.rt_fallback is None


def test_old_websockets_is_reported(monkeypatch):
    import websockets
    from livesubs import doctor
    monkeypatch.setattr(websockets, "__version__", "12.0", raising=False)
    assert "太旧" in doctor.websockets_problem()
