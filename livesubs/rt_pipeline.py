"""realtime 档在 engine 里的那一半：收字流 → 切句 → 更新字幕条 → 配对写记录。

都在 engine 主线程里跑（网络在 rt_client 的后台线程里）。engine 只需要：
  start() / on_audio() / on_event() / tick() / finish() / stop()
"""
from __future__ import annotations

import datetime as dt
import time

from . import config as config_mod
from . import paths
from .rt_client import RealtimeClient
from .rt_text import Pairer, RollingLine, StreamSplitter
from .rt_usage import UsageMeter

SPLIT_IDLE_SECS = 6.0          # 半句话挂这么久没有新字就收句（实测一句话中间最长停过 4.4 秒）
RENDER_EVERY = 0.25
ONE_SIDED_SECS = 12.0          # 连着这么久只来了一路字（只有中文或只有原文）就报警
ONE_SIDED_MIN_CHARS = 15       # 另一路至少已经来了这么多字才算数（免得刚开口就报）


class RtPipeline:
    def __init__(self, eng, api_key: str, meter: UsageMeter):
        self.eng = eng
        r = eng.cfg["realtime"]
        self.meter = meter
        self.client = RealtimeClient(r, api_key, emit=lambda ev: eng.put(("rt", self, ev)), meter=meter,
                                     log=eng.log, finish_wait=15.0)
        self.lang = config_mod.lang_of(eng.cfg)       # 用户说要听的语言；真正放的是什么由服务器自动判断
        # "ja" 这一路是原文（不一定是日语，名字没改是为了老记录、老配置还能用）
        self.split = {"ja": StreamSplitter(r["ja_max_chars"], SPLIT_IDLE_SECS, source=True, west=self.lang.spaced),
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
        # 排查用的计数：日志里默认不写字幕内容，但两路各来了多少字一定要记，
        # 不然「只有中文没有日语」这种事过后查不出来
        self.chars = {"ja": 0, "zh": 0}            # 这次运行累计收到的字数
        self._sess_chars = {"ja": 0, "zh": 0}      # 这次会话收到的字数
        self._sess_first = {"ja": None, "zh": None}  # 这次会话里每一路第一个字来的时刻
        self._sess_start = None
        self._sess_n = 0
        self._warned_one_sided = False

    @property
    def src(self) -> str:
        """原文那一路在日志和提示里叫什么。听到的明显不是日语时，不能还说「日语原文」。"""
        return "原文" if self.split["ja"].west != self.lang.spaced else f"{self.lang.name}原文"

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
            n = len(ev["text"])
            self.chars[k] += n
            self._sess_chars[k] += n
            if self._sess_first[k] is None and n:
                self._sess_first[k] = now
            for s in self.split[k].feed(ev["text"], ev["t"], now):
                self._closed(k, s, now)
            self._dirty = True
            self._render(now)
        elif kind == "state":
            prev, self.state = self.state, ev["state"]
            if self.state == "live" and prev != "live":
                self._sess_n += 1
                self._sess_chars = {"ja": 0, "zh": 0}
                self._sess_first = {"ja": None, "zh": None}
                self._sess_start = time.monotonic()
            elif prev == "live" and self.state != "live":
                self._log_session()
        elif kind == "done":
            self.done = True

    def _closed(self, k: str, s, now: float):
        self.counts[k] += 1
        self.line[k].add(s.text, now)
        self.pairer.add(k, s)
        if self.eng.debug:
            self.eng.log.info("同传 %s [%.1f-%.1f] %s", "原" if k == "ja" else "中", s.t0, s.t1, s.text)

    def _log_session(self):
        """一次会话结束：记下两路各收到多少字（不写内容）。"""
        if self._sess_start is None:
            return
        now = time.monotonic()
        ja, zh = self._sess_chars["ja"], self._sess_chars["zh"]

        def first(k):
            t = self._sess_first[k]
            return "没来过" if t is None else f"连上后 {t - self._sess_start:.1f} 秒来第一个字"
        self.eng.log.info("同传第 %d 次会话收到：%s %d 字（%s），中文译文 %d 字（%s）；这次运行累计 原文 %d 句、中文 %d 句",
                          self._sess_n, self.src, ja, first("ja"), zh, first("zh"), self.counts["ja"], self.counts["zh"])
        if (ja == 0) != (zh == 0) and max(ja, zh) >= ONE_SIDED_MIN_CHARS:
            self.eng.log.warning("同传第 %d 次会话只收到了%s，%s一个字都没有（会话长 %.0f 秒）", self._sess_n,
                                 "中文译文" if ja == 0 else self.src, self.src if ja == 0 else "中文译文",
                                 now - self._sess_start)
        self._sess_start = None

    def _check_one_sided(self, now: float):
        """连着的时候只来一路字：当场在日志里报警，并在字幕条上提示一次。"""
        if self._warned_one_sided or self.state != "live" or self._sess_start is None:
            return
        ja, zh = self._sess_chars["ja"], self._sess_chars["zh"]
        if ja and zh:
            return
        have = "zh" if zh else "ja"
        t0 = self._sess_first[have]
        if t0 is None or self._sess_chars[have] < ONE_SIDED_MIN_CHARS or now - t0 < ONE_SIDED_SECS:
            return
        self._warned_one_sided = True
        missing = self.src if have == "zh" else "中文译文"
        self.eng.log.warning("同传：%s已经来了 %d 字、过了 %.0f 秒，%s那一路还一个字都没有",
                             "中文译文" if have == "zh" else self.src, self._sess_chars[have], now - t0, missing)
        self.eng.overlay.status(f"没有收到{missing}（详情见 data/logs/engine.log）", "warn", 8)

    def tick(self, now: float):
        self._check_one_sided(now)
        for k, sp in self.split.items():
            for s in sp.tick(now):
                self._closed(k, s, now)
                self._dirty = True
        self._write(self.pairer.resolve(self.eng.t))
        if now - self._last_render >= RENDER_EVERY:
            self._render(now)

    def _render(self, now: float):
        self._last_render = now
        ja, _ = self.line["ja"].render(self.split["ja"].partial, now, west=self.split["ja"].west)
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
                "ja_chars": self.chars["ja"], "zh_chars": self.chars["zh"],
                "rows": {k: self.counts[k] for k in ("ok", "ja_only", "zh_only")},
                "dropped_frames": self.client.dropped_frames,
                "ja_stamp_lag_ms": summarize(self.lags["ja"]), "zh_stamp_lag_ms": summarize(self.lags["zh"])}


def new_meter(cfg: dict) -> UsageMeter:
    r = cfg["realtime"]
    return UsageMeter(paths.RT_USAGE_FILE, r["max_minutes_per_day"], r["price_per_minute"])
