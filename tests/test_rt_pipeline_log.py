"""realtime 档的排查日志：两路各来了多少字一定要记；只来一路要报警。"""
import logging
import time

from livesubs import config, rt_pipeline
from livesubs.rt_usage import UsageMeter


class FakeOverlay:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((name, a))


class FakeEng:
    def __init__(self):
        self.cfg = config.merge({"profile": "realtime"})
        self.log = logging.getLogger("test-rt-pipeline")
        self.overlay = FakeOverlay()
        self.t = 0.0
        self.debug = False
        self.kept = 0
        self.recorder = None
        self._id = 0

    def put(self, ev):
        pass

    def next_id(self):
        self._id += 1
        return self._id


def make(tmp_path):
    eng = FakeEng()
    r = eng.cfg["realtime"]
    meter = UsageMeter(tmp_path / "usage.json", r["max_minutes_per_day"], r["price_per_minute"])
    return eng, rt_pipeline.RtPipeline(eng, "k", meter)


def delta(p, k, text, t=1.0):
    p.on_event({"type": "delta", "k": k, "text": text, "t": t})


def test_session_summary_counts_both_streams(tmp_path, caplog):
    eng, p = make(tmp_path)
    caplog.set_level(logging.INFO, logger="test-rt-pipeline")
    p.on_event({"type": "state", "state": "live"})
    delta(p, "ja", "こんにちは。")
    delta(p, "zh", "你好。")
    p.on_event({"type": "state", "state": "standby"})
    line = [r.getMessage() for r in caplog.records if "会话收到" in r.getMessage()]
    assert len(line) == 1 and "日语原文 6 字" in line[0] and "中文译文 3 字" in line[0]
    assert "こんにちは" not in caplog.text and "你好" not in caplog.text      # 默认不写内容
    assert p.stats()["ja_chars"] == 6 and p.stats()["zh_chars"] == 3
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_only_chinese_warns_once_live_and_at_session_end(tmp_path, caplog, monkeypatch):
    eng, p = make(tmp_path)
    caplog.set_level(logging.INFO, logger="test-rt-pipeline")
    p.on_event({"type": "state", "state": "live"})
    delta(p, "zh", "这是一段只有中文译文、没有日语原文的字幕内容。")
    now = time.monotonic()
    p.tick(now + 1)                                   # 才过 1 秒：不报
    assert not [c for c in eng.overlay.calls if c[0] == "status"]
    p.tick(now + rt_pipeline.ONE_SIDED_SECS + 1)      # 过了门槛：报
    p.tick(now + rt_pipeline.ONE_SIDED_SECS + 2)      # 只报一次
    status = [c for c in eng.overlay.calls if c[0] == "status"]
    assert len(status) == 1 and "日语原文" in status[0][1][0]
    p.on_event({"type": "state", "state": "retry"})
    warns = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warns) == 2 and "日语原文" in warns[0] and "只收到了中文译文" in warns[1]


def test_both_streams_never_warn(tmp_path, caplog):
    eng, p = make(tmp_path)
    p.on_event({"type": "state", "state": "live"})
    delta(p, "zh", "这是一段足够长的中文译文内容，用来过字数门槛。")
    delta(p, "ja", "これは十分に長い日本語の原文です。")
    p.tick(time.monotonic() + 60)
    assert not [c for c in eng.overlay.calls if c[0] == "status"]


def test_label_when_audio_is_not_japanese(tmp_path, caplog):
    eng, p = make(tmp_path)
    caplog.set_level(logging.INFO, logger="test-rt-pipeline")
    p.on_event({"type": "state", "state": "live"})
    delta(p, "ja", "Good morning everyone, how are you? Did you sleep well last night? ")
    p.on_event({"type": "state", "state": "standby"})
    line = [r.getMessage() for r in caplog.records if "会话收到" in r.getMessage()][0]
    assert "原文" in line and "日语原文" not in line
