"""realtime 档在 engine 里的那一半：收字流 → 切句 → 更新字幕条 → 配对写记录。

都在 engine 主线程里跑（网络在 rt_client 的后台线程里）。engine 只需要：
  start() / on_audio() / on_event() / tick() / finish() / stop()
"""
from __future__ import annotations

import datetime as dt
import time

from . import paths
from .rt_client import RealtimeClient
from .rt_text import Pairer, RollingLine, StreamSplitter
from .rt_usage import UsageMeter

SPLIT_IDLE_SECS = 6.0          # 半句话挂这么久没有新字就收句（实测一句话中间最长停过 4.4 秒）
RENDER_EVERY = 0.25


class RtPipeline:
    def __init__(self, eng, api_key: str, meter: UsageMeter):
        self.eng = eng
        r = eng.cfg["realtime"]
        self.meter = meter
        self.client = RealtimeClient(r, api_key, emit=lambda ev: eng.put(("rt", self, ev)), meter=meter,
                                     log=eng.log, finish_wait=15.0)
        self.split = {"ja": StreamSplitter(r["ja_max_chars"], SPLIT_IDLE_SECS),
                      "zh": StreamSplitter(r["zh_max_chars"], SPLIT_IDLE_SECS)}
        # 字幕条一行最多放两行字：滚动行控制在一句半以内，免得被字幕窗从头截掉
        self.line = {"ja": RollingLine(int(r["ja_max_chars"] * 1.5)), "zh": RollingLine(int(r["zh_max_chars"] * 1.5))}
        self.pairer = Pairer(lag=float(r["pair_lag_secs"]))
        self.entry_id = eng.next_id()          # 字幕条上只用这一条，一直更新它
        self.state = "standby"
        self.done = False
        self.counts = {"ja": 0, "zh": 0, "ok": 0, "ja_only": 0, "zh_only": 0}
        self.lags = {"ja": [], "zh": []}       # 每段字的时间戳比「声音已经放到哪」晚多少毫秒
        self._shown = None
        self._last_render = 0.0
        self._dirty = False

    def start(self):
        self.client.start()

    def on_audio(self, frame: bytes, t: float, speaking: bool):
        self.client.feed(frame, t, speaking)

    def finish(self):
        self.client.finish()

    # ------------------------------------------------------------ 收到网络线程的事件
    def on_event(self, ev: dict):
        kind = ev["type"]
        if kind == "delta":
            now = time.monotonic()
            k = ev["k"]
            if len(self.lags[k]) < 5000:
                self.lags[k].append((self.eng.t - ev["t"]) * 1000)
            for s in self.split[k].feed(ev["text"], ev["t"], now):
                self._closed(k, s, now)
            self._dirty = True
            self._render(now)
        elif kind == "state":
            self.state = ev["state"]
        elif kind == "done":
            self.done = True

    def _closed(self, k: str, s, now: float):
        self.counts[k] += 1
        self.line[k].add(s.text, now)
        self.pairer.add(k, s)
        if self.eng.debug:
            self.eng.log.info("同传 %s [%.1f-%.1f] %s", "日" if k == "ja" else "中", s.t0, s.t1, s.text)

    def tick(self, now: float):
        for k, sp in self.split.items():
            for s in sp.tick(now):
                self._closed(k, s, now)
                self._dirty = True
        self._write(self.pairer.resolve(self.eng.t))
        if now - self._last_render >= RENDER_EVERY:
            self._render(now)

    def _render(self, now: float):
        self._last_render = now
        ja, _ = self.line["ja"].render(self.split["ja"].partial, now)
        zh, _ = self.line["zh"].render(self.split["zh"].partial, now)
        if not (ja or zh):
            self._shown = None          # 两行都过期了：下次哪怕是一模一样的一句也要重新显示
            return
        if (ja, zh) == self._shown:
            return
        self._shown = (ja, zh)
        # 整行的明暗是字幕窗按「定稿没有」算的：这里一直给「定稿」，免得一句一收就忽明忽暗
        self.eng.overlay.set(self.entry_id, ja, True, zh, True)

    def _write(self, rows: list[dict]):
        for row in rows:
            self.counts[row["status"]] += 1
            self.eng.kept += 1
            if self.eng.recorder:
                row = {"id": self.eng.next_id(), **row,
                       "wall": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
                self.eng.recorder.write(row)

    # ------------------------------------------------------------ 收尾
    def flush(self):
        """把还挂着的半句、还没配对的句子都写进记录。"""
        now = time.monotonic()
        for k, sp in self.split.items():
            for s in sp.flush():
                self._closed(k, s, now)
        self._write(self.pairer.resolve(self.eng.t, flush=True))

    def stop(self, wait: float = 0.6):
        self.client.close(wait)

    def stats(self) -> dict:
        from .engine import summarize
        return {"state": self.state, "sessions": self.client.sessions, "sent_secs": round(self.client.sent_secs, 1),
                "ja_sentences": self.counts["ja"], "zh_sentences": self.counts["zh"],
                "rows": {k: self.counts[k] for k in ("ok", "ja_only", "zh_only")},
                "dropped_frames": self.client.dropped_frames,
                "ja_stamp_lag_ms": summarize(self.lags["ja"]), "zh_stamp_lag_ms": summarize(self.lags["zh"])}


def new_meter(cfg: dict) -> UsageMeter:
    r = cfg["realtime"]
    return UsageMeter(paths.RT_USAGE_FILE, r["max_minutes_per_day"], r["price_per_minute"])
