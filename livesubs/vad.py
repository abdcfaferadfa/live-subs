"""Silero VAD（onnx）的薄封装。不 import torch。"""
from __future__ import annotations

import numpy as np

FRAME = 512      # 32 毫秒 @ 16 kHz
CONTEXT = 64
RATE = 16000
FRAME_SECS = FRAME / RATE


class Vad:
    def __init__(self, model_path=None):
        import onnxruntime as ort
        from . import paths
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.log_severity_level = 3
        self.session = ort.InferenceSession(str(model_path or paths.VAD_ONNX), sess_options=opts,
                                            providers=["CPUExecutionProvider"])
        self._sr = np.array(RATE, dtype=np.int64)
        self.reset()

    def reset(self):
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._ctx = np.zeros((1, CONTEXT), dtype=np.float32)

    def prob(self, frame_s16: bytes | np.ndarray) -> float:
        """一帧 512 个 int16 采样点 → 这一帧是人声的可能性（0~1）。"""
        if isinstance(frame_s16, (bytes, bytearray, memoryview)):
            x = np.frombuffer(frame_s16, dtype=np.int16)
        else:
            x = frame_s16
        if x.dtype != np.float32:
            x = x.astype(np.float32) / 32768.0
        if x.shape[0] != FRAME:
            raise ValueError(f"VAD 一帧要 {FRAME} 个采样点，收到 {x.shape[0]}")
        inp = np.concatenate([self._ctx, x[None, :]], axis=1)
        out, state = self.session.run(None, {"input": inp, "state": self._state, "sr": self._sr})
        self._state = state
        self._ctx = inp[:, -CONTEXT:]
        return float(out[0, 0])
