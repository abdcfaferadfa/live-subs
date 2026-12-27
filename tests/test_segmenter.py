from livesubs.segmenter import FRAME_SECS, SegConfig, Segmenter


def feed(seg, pattern):
    """pattern: [(概率, 秒数), ...] → 所有事件"""
    out = []
    for prob, secs in pattern:
        for _ in range(round(secs / FRAME_SECS)):
            out += seg.push(prob)
    return out


def kinds(evs):
    return [(e["type"], e.get("reason")) for e in evs]


def test_silence_never_triggers():
    assert feed(Segmenter(), [(0.01, 20)]) == []


def test_normal_pause():
    seg = Segmenter()
    evs = feed(seg, [(0.0, 1), (0.9, 2), (0.0, 1)])
    assert kinds(evs) == [("speech_start", None), ("flush", "pause")]
    start, flush = evs
    assert abs(start["t"] - 1.0) < 0.05
    assert abs(flush["speech_end"] - 3.0) < 0.05
    assert abs(flush["t"] - 3.4) < 0.05           # 400 毫秒停顿
    assert abs(flush["voiced"] - 2.0) < 0.05


def test_pause_shrinks_after_6s_and_10s():
    seg = Segmenter()
    evs = feed(seg, [(0.9, 7), (0.0, 1)])
    f = [e for e in evs if e["type"] == "flush"][0]
    assert abs((f["t"] - f["speech_end"]) - 0.25) < 0.04
    seg = Segmenter()
    evs = feed(seg, [(0.9, 10.5), (0.0, 1)])
    f = [e for e in evs if e["type"] == "flush"][0]
    assert abs((f["t"] - f["speech_end"]) - 0.15) < 0.04


def test_short_pause_does_not_flush():
    seg = Segmenter()
    evs = feed(seg, [(0.9, 2), (0.0, 0.3), (0.9, 2), (0.0, 1)])
    assert kinds(evs) == [("speech_start", None), ("flush", "pause")]


def test_force_flush_waits_for_a_gap_after_12s():
    seg = Segmenter()
    # 12.5 秒不停，然后一帧小间隙（概率 0.4：没到停止门槛，但低于 0.5）
    evs = feed(seg, [(0.9, 12.5)])
    assert [e for e in evs if e["type"] == "flush"] == []     # 满 12 秒不会闭眼切
    evs = seg.push(0.4)
    assert kinds(evs) == [("flush", "force")]
    assert seg.speaking                                           # 还在说，接着算下一段
    evs = feed(seg, [(0.9, 1), (0.0, 1)])
    assert kinds(evs) == [("flush", "pause")]


def test_hard_flush_at_15s():
    seg = Segmenter()
    evs = feed(seg, [(0.9, 15.2)])
    fl = [e for e in evs if e["type"] == "flush"]
    assert len(fl) == 1 and fl[0]["reason"] == "hard"
    assert abs(fl[0]["t"] - 15.0) < 0.1


def test_short_noise_is_marked_short():
    seg = Segmenter()
    evs = feed(seg, [(0.0, 1), (0.9, 0.2), (0.0, 1)])
    assert kinds(evs) == [("speech_start", None), ("flush", "short")]


def test_two_frame_blip_does_not_start():
    seg = Segmenter()
    assert feed(seg, [(0.0, 1), (0.9, 0.064), (0.0, 1)]) == []


def test_finish_flushes_open_speech():
    seg = Segmenter()
    feed(seg, [(0.9, 2)])
    assert kinds(seg.finish()) == [("flush", "end")]
    assert seg.finish() == []


def test_config_from_dict():
    c = SegConfig.from_cfg({"start_threshold": 0.6, "pause_ms": 500, "merge_gap_ms": 800})
    assert c.start_threshold == 0.6 and c.pause_ms == 500


def test_voiced_between_looks_at_its_own_time_range():
    s = Segmenter()
    for p in [0.9] * 100 + [0.0] * 30 + [0.9] * 20 + [0.0] * 30:      # 说 3.2 秒，停 0.96 秒，再说 0.64 秒
        s.push(p)
    assert abs(s.voiced_between(0.0, 3.3) - 3.2) < 0.05
    assert abs(s.voiced_between(4.0, 5.0) - 0.64) < 0.05              # 后一句的人声算后一句的
    assert s.voiced_between(3.3, 4.1) < 0.05
    assert abs(s.voiced_between(0, 100) - s.total_voiced) < 1e-6
