"""切句状态机：输入每帧的人声概率，输出事件。纯逻辑，不碰 IO。

事件（都是 dict）：
  {"type": "speech_start", "t": 开口的时间}
  {"type": "flush", "t": 现在, "reason": "pause"|"short"|"force"|"hard"|"end",
   "speech_end": 最后一帧人声结束的时间, "voiced": 这一段里人声的总秒数}
时间 t = 已处理的帧数 × 0.032 秒（声音时间轴）。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

FRAME_SECS = 512 / 16000


@dataclass
class SegConfig:
    start_threshold: float = 0.5
    end_threshold: float = 0.35
    start_frames: int = 3
    pause_ms: float = 400
    pause_ms_after_6s: float = 250
    pause_ms_after_10s: float = 150
    force_flush_secs: float = 12
    hard_flush_secs: float = 15
    min_speech_ms: float = 250

    @classmethod
    def from_cfg(cls, vad_cfg: dict) -> "SegConfig":
        keys = cls.__dataclass_fields__.keys()
        return cls(**{k: vad_cfg[k] for k in keys if k in vad_cfg})


class Segmenter:
    def __init__(self, cfg: SegConfig | None = None):
        self.cfg = cfg or SegConfig()
        self.n = 0                 # 已处理帧数
        self.speaking = False
        self.above = 0             # 连续多少帧 ≥ 开始门槛
        self.seg_start = 0.0       # 当前这段从哪开始
        self.voiced_frames = 0     # 当前这段里人声帧数
        self.silence = 0           # 连续多少帧 < 停止门槛
        self.last_voiced_t = 0.0   # 最后一帧人声的结束时间
        self.total_voiced = 0.0    # 开机以来人声总秒数
        self.voiced_spans: deque = deque(maxlen=4000)   # 人声区间 [开始, 结束]，挨着的并在一起

    def _mark(self, a: float, b: float):
        """记下 [a, b] 这段是人声。"""
        self.total_voiced += b - a
        if self.voiced_spans and a - self.voiced_spans[-1][1] <= 1e-6:
            self.voiced_spans[-1][1] = b
        else:
            self.voiced_spans.append([a, b])

    def voiced_between(self, t0: float, t1: float) -> float:
        """[t0, t1] 这段时间里有多少秒人声。"""
        total = 0.0
        for a, b in reversed(self.voiced_spans):
            if b <= t0:
                break
            lo, hi = max(a, t0), min(b, t1)
            if hi > lo:
                total += hi - lo
        return total

    @property
    def t(self) -> float:
        return self.n * FRAME_SECS

    def _pause_needed(self, dur: float) -> float:
        c = self.cfg
        if dur >= 10:
            return c.pause_ms_after_10s / 1000
        if dur >= 6:
            return c.pause_ms_after_6s / 1000
        return c.pause_ms / 1000

    def _flush(self, reason: str) -> dict:
        ev = {"type": "flush", "t": self.t, "reason": reason, "speech_end": self.last_voiced_t,
              "voiced": self.voiced_frames * FRAME_SECS}
        self.voiced_frames = 0
        self.silence = 0
        self.seg_start = self.t
        return ev

    def push(self, prob: float) -> list[dict]:
        c = self.cfg
        self.n += 1
        t = self.t
        out: list[dict] = []
        if not self.speaking:
            if prob >= c.start_threshold:
                self.above += 1
                if self.above >= c.start_frames:
                    self.speaking = True
                    self.seg_start = t - self.above * FRAME_SECS
                    self.voiced_frames = self.above
                    self._mark(self.seg_start, t)
                    self.silence = 0
                    self.last_voiced_t = t
                    self.above = 0
                    out.append({"type": "speech_start", "t": self.seg_start})
            else:
                self.above = 0
            return out

        if prob >= c.end_threshold:
            self.silence = 0
            self.voiced_frames += 1
            self._mark(t - FRAME_SECS, t)
            self.last_voiced_t = t
        else:
            self.silence += 1

        dur = t - self.seg_start
        sil = self.silence * FRAME_SECS
        if sil >= self._pause_needed(dur) - 1e-9:
            short = self.voiced_frames * FRAME_SECS < c.min_speech_ms / 1000
            out.append(self._flush("short" if short else "pause"))
            self.speaking = False
            self.above = 0
        elif dur >= c.hard_flush_secs:
            out.append(self._flush("hard"))
        elif dur >= c.force_flush_secs and prob < c.start_threshold:
            # 说满 12 秒：等到一帧小间隙再切，不在字中间闭眼切
            out.append(self._flush("force"))
        return out

    def finish(self) -> list[dict]:
        """声音没了（文件放完）：还在说话就收尾。"""
        if self.speaking:
            self.speaking = False
            short = self.voiced_frames * FRAME_SECS < self.cfg.min_speech_ms / 1000
            return [self._flush("short" if short else "end")]
        return []
