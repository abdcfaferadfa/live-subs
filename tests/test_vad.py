import wave
from pathlib import Path

import numpy as np
import pytest

from livesubs.vad import FRAME, Vad

CLIP = Path.home() / "workspace/outputs/live-subs-2026-12/bench/audio/yt_interview.wav"


def test_silence_is_not_speech():
    v = Vad()
    probs = [v.prob(np.zeros(FRAME, dtype=np.int16)) for _ in range(30)]
    assert max(probs) < 0.1


def test_wrong_frame_size():
    with pytest.raises(ValueError):
        Vad().prob(np.zeros(100, dtype=np.int16))


def test_accepts_bytes():
    assert 0 <= Vad().prob(b"\x00" * (FRAME * 2)) <= 1


@pytest.mark.skipif(not CLIP.exists(), reason="没有 bench 音频")
def test_speech_clip_has_speech():
    w = wave.open(str(CLIP))
    pcm = np.frombuffer(w.readframes(16000 * 20), dtype=np.int16)
    v = Vad()
    probs = [v.prob(pcm[i:i + FRAME]) for i in range(0, len(pcm) - FRAME, FRAME)]
    assert np.mean(np.array(probs) > 0.5) > 0.4


@pytest.mark.slow
@pytest.mark.skipif(not CLIP.exists(), reason="没有 bench 音频")
def test_matches_official_wrapper():
    """自己的封装和 silero_vad 官方函数逐帧对比，差值 < 0.01。会 import torch。"""
    torch = pytest.importorskip("torch")
    silero_vad = pytest.importorskip("silero_vad")
    w = wave.open(str(CLIP))
    pcm = np.frombuffer(w.readframes(16000 * 30), dtype=np.int16)
    model = silero_vad.load_silero_vad(onnx=True)
    v = Vad()
    worst = 0.0
    for i in range(0, len(pcm) - FRAME, FRAME):
        mine = v.prob(pcm[i:i + FRAME])
        ref = float(model(torch.from_numpy(pcm[i:i + FRAME].astype(np.float32) / 32768.0), 16000).item())
        worst = max(worst, abs(mine - ref))
    assert worst < 0.01
