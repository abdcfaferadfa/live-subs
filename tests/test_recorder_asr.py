import json
import struct

from livesubs import asr_client
from livesubs.recorder import Recorder, jsonl_to_srt, srt_time


def test_srt_time():
    assert srt_time(0) == "00:00:00,000"
    assert srt_time(3723.4567) == "01:02:03,457"
    assert srt_time(59.9996) == "00:01:00,000"


def test_jsonl_to_srt():
    rows = [
        {"id": 2, "t0": 5.0, "t1": 7.0, "ja": "二", "zh": "二号", "status": "ok"},
        {"id": 1, "t0": 1.0, "t1": 3.0, "ja": "一", "zh": "一号", "status": "ok"},
        {"id": 3, "t0": 8.0, "t1": 8.5, "ja": "あ", "zh": "", "status": "dropped:too_short"},
        {"id": 4, "t0": 9.0, "t1": 10.0, "ja": "四", "zh": "", "status": "skipped_backlog"},
    ]
    srt = jsonl_to_srt(rows)
    blocks = srt.strip().split("\n\n")
    assert len(blocks) == 3                                   # 被丢的不写
    assert blocks[0] == "1\n00:00:01,000 --> 00:00:05,000\n一\n一号"
    assert blocks[1].splitlines()[1] == "00:00:05,000 --> 00:00:09,000"
    assert blocks[2].splitlines()[2:] == ["四"]               # 没有中文就只有日语


def test_recorder_writes_both(tmp_path):
    r = Recorder(tmp_path / "x.jsonl")
    r.write({"id": 1, "t0": 0.5, "t1": 2.0, "ja": "こんにちは", "zh": "你好", "status": "ok"})
    r.close()
    r.close()
    assert json.loads((tmp_path / "x.jsonl").read_text(encoding="utf-8"))["zh"] == "你好"
    assert "こんにちは\n你好" in (tmp_path / "x.srt").read_text(encoding="utf-8")


def test_frame_pack_unpack():
    pcm = b"\x01\x02" * 100
    data = asr_client.audio_frame(pcm) + asr_client.flush_frame(17) + asr_client.end_frame()
    assert data[:5] == b"A" + struct.pack("<I", 200)
    frames, rest = asr_client.unpack_frames(data)
    assert rest == b""
    assert frames == [(b"A", pcm), (b"F", struct.pack("<I", 17)), (b"E", b"")]
    frames, rest = asr_client.unpack_frames(data[:-3] if False else data[:7])
    assert frames == [] and rest == data[:7]                  # 不够一帧：留着


def test_recorder_sorts_by_time_on_close(tmp_path):
    r = Recorder(tmp_path / "a.jsonl")
    r.write({"id": 3, "t0": 41.7, "t1": 42.1, "ja": "せ", "zh": "", "status": "dropped:too_short"})
    r.write({"id": 1, "t0": 21.9, "t1": 25.6, "ja": "一", "zh": "一号", "status": "ok"})
    r.write({"id": 2, "t0": 26.2, "t1": 31.6, "ja": "二", "zh": "二号", "status": "ok"})
    r.close()
    rows = [json.loads(l) for l in (tmp_path / "a.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [x["id"] for x in rows] == [1, 2, 3]
