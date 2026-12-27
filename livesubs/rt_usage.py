"""realtime 档的用量小账本：每天发给 OpenAI 多少秒声音，记在一个小 JSON 文件里。

文件长这样：{"2026-12-27": 812.4, "2026-12-28": 95.0}（单位：秒）。
实时服务和 --file 可能同时在跑，所以每次存盘都是「上锁 → 读出文件里的数 → 加上我这段时间新增的 → 写回」。
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import math
import os
import threading
import time
from pathlib import Path

KEEP_DAYS = 90


def today_key() -> str:
    return dt.date.today().isoformat()


def read_usage_checked(path: Path) -> tuple[dict, str | None]:
    """读账本，返回 (内容, 哪里坏了)。文件不存在 = 还没用过，是正常的（空账本、没坏）。

    文件在、但读不出来或内容不对（不是 JSON、值不是数字、负数）都算坏：这时不知道今天到底用了多少，
    不能当成 0。
    """
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as e:
        return {}, f"读不了（{type(e).__name__}）"
    try:
        data = json.loads(raw)
    except ValueError:
        return {}, "内容不是正常的 JSON"
    if not isinstance(data, dict):
        return {}, "内容不是「日期: 秒数」的表"
    out = {}
    for k, v in data.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return {}, f"{k} 那天的值不是数字"
        if v < 0:
            return {}, f"{k} 那天的值是负数"
        out[str(k)] = float(v)
    return out, None


def read_usage(path: Path) -> dict:
    """只要内容、不管坏没坏（坏了给空表）。要判断上限的地方请用 read_usage_checked。"""
    return read_usage_checked(path)[0]


def broken_text(path: Path, why: str) -> str:
    return f"用量账本文件损坏（{why}）：{path}。删掉这个文件可以重置（今天的用量会从 0 重新记）"


def summary(path: Path, price_per_minute: float, day: str | None = None) -> dict:
    """今天用了多少：{"minutes": 分钟, "usd": 折合美元}。"""
    data, bad = read_usage_checked(path)
    secs = data.get(day or today_key(), 0.0)
    out = {"minutes": round(secs / 60, 2), "usd": round(secs / 60 * price_per_minute, 3)}
    if bad:
        out["broken"] = broken_text(path, bad)       # 文件坏了：上面的 0 不可信
    return out


class UsageMeter:
    def __init__(self, path: Path, max_minutes_per_day: float = 240, price_per_minute: float = 0.034,
                 save_every_secs: float = 5.0, today=today_key):
        self.path = Path(path)
        self.max_minutes = float(max_minutes_per_day)
        self.price = float(price_per_minute)
        self.save_every = save_every_secs
        self._today = today
        self._lock = threading.Lock()
        self._day = today()
        self.broken: str | None = None                               # 账本坏了的说明（给用户看）；没坏是 None
        self._saved = self._read_day(self._day)                      # 文件里今天已有的（含别的进程记的）
        self._unsaved = 0.0                                          # 我新增、还没写进文件的
        self._spill = 0.0                                            # 半夜换天存盘失败期间新发的（其实算新一天的）
        self.session_secs = 0.0                                      # 这次运行一共发了多少秒
        self.reread_every = 3.0
        self._last_read = time.monotonic()

    def _read_day(self, day: str) -> float:
        """文件里某一天的数。文件坏了就记下来（之后 over_limit 一直是 True），不当成 0 悄悄放行。"""
        data, bad = read_usage_checked(self.path)
        if bad:
            self.broken = broken_text(self.path, bad)
        return data.get(day, 0.0)

    def add(self, secs: float):
        """记一笔（发出去 secs 秒声音）。攒够 save_every 秒存一次盘。"""
        with self._lock:
            day = self._today()
            if day != self._day:           # 过了半夜：先把昨天的存掉，存成了才换到新的一天
                self._save_locked()
                if self._unsaved <= 0:
                    self._day, self._saved, self._spill = day, self._read_day(day), 0.0
                else:
                    self._spill += secs    # 昨天的还没存成：这几秒先跟着昨天一起攒，但算上限时要算进今天
            self._unsaved += secs
            self.session_secs += secs
            if self._unsaved >= self.save_every:
                self._save_locked()

    def save(self):
        with self._lock:
            self._save_locked()

    def _save_locked(self):
        if self._unsaved <= 0 or self.broken:
            return                         # 启动时账本就是坏的：不去盖它，等用户处理
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path.with_suffix(".lock"), "w") as lk:
                for i in range(20):        # 抢锁最多等 0.4 秒：别的进程占着就下次再存，不能卡住关闭
                    try:
                        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if i == 19:
                            return
                        time.sleep(0.02)
                data, bad = read_usage_checked(self.path)
                if bad:
                    # 跑到一半文件坏了（今天用了多少我自己还记着）：留个底再重写，别悄悄把以前的记录盖掉
                    os.replace(self.path, self.path.with_suffix(".bad"))
                    data = {self._day: self._saved}
                data[self._day] = round(data.get(self._day, 0.0) + self._unsaved, 3)
                for k in sorted(data)[:-KEEP_DAYS]:
                    del data[k]
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
                os.replace(tmp, self.path)
                self._saved = data[self._day]
                self._unsaved = 0.0
        except OSError:
            pass                           # 存不了就先攒着，下次再试；不能因为记账把字幕弄停

    def seconds_today(self) -> float:
        with self._lock:
            now = time.monotonic()
            day = self._today()
            if day != self._day:           # 过了半夜
                self._save_locked()
                if self._unsaved <= 0:
                    self._day, self._last_read, self._spill = day, now, 0.0
                    self._saved = self._read_day(day)
                else:
                    # 昨天的没存成（还停在昨天）：今天的数 = 文件里今天已有的 + 换天后我新发的，不能当成 0
                    return self._read_day(day) + self._spill
            elif now - self._last_read >= self.reread_every:
                # 隔一会儿重读文件：别的进程（比如同时在跑的 --file）花掉的也要算进上限
                self._last_read = now
                self._saved = max(self._saved, read_usage(self.path).get(self._day, 0.0))
            return self._saved + self._unsaved

    def minutes_today(self) -> float:
        return self.seconds_today() / 60

    def cost_today(self) -> float:
        return self.minutes_today() * self.price

    def over_limit(self) -> bool:
        """今天是不是已经用到上限了（上限 ≤ 0 = 不限）。账本坏了也按「已到上限」算：不知道用了多少就不发。"""
        if self.max_minutes <= 0:
            return False
        mins = self.minutes_today()        # 先算：里面可能发现账本坏了
        return bool(self.broken) or mins >= self.max_minutes

    def limit_reason(self) -> str:
        """over_limit() 为 True 时给用户看的原因。"""
        if self.broken:
            return self.broken
        return f"今天已用 {self.minutes_today():.0f} 分钟，上限 {self.max_minutes:g} 分钟"
