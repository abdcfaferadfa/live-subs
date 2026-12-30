"""把识别吐出来的临时字 / 定稿字拼成「一条字幕」。纯逻辑，不碰 IO。

时间有两种：
  t    —— 声音时间轴（秒），用来判断「停顿够不够久」这类和内容有关的事；
  wall —— 墙上时钟（秒，单调），只用来等识别进程的回应（它慢是因为机器，不是因为内容）。

返回的动作（tuple）：
  ("show", id, 原文, settled)   更新这条字幕的原文行；settled = 这时没有临时字
  ("close", Closed)             这条收句了，可以过滤、送翻译
  ("drop", id)                  这条显示过，但最后什么都没有，撤掉
  ("asr_timeout",)              发了定稿指令 3 秒没回应，识别进程该重启了
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from .filters import SENT_END, looks_complete
from .lang import JA, Lang, clean_ja

GRACE = 0.12           # flushed 之后再等这么久收迟到的定稿字
PARTIAL_WAIT = 1.0     # 没有定稿字只有临时字时，最多再等这么久
FLUSH_TIMEOUT = 3.0    # 发了 F 这么久没等到 flushed
START_SLACK = 0.1      # 开口要 3 帧才确认，判断「到点没开口」时多等这么久
STALE_WAIT = 1.0       # 手上有字、没有定稿指令在等、也没人在说话：这么久没动静就收句
EDGE = 0.05            # 比较「这段字在定稿点之前还是之后」时的余量
VOICE_SLACK = 0.15     # 算一句里有多少人声时，两头各放宽这么多（识别给的时间不是很准）


@dataclass
class Closed:
    id: int
    text: str
    t0: float
    t1: float
    voiced: float
    from_partial: bool = False
    fast_text: str = ""      # 「快的」那路最后一版临时字（只为记录、对比用）
    reason: str = ""


@dataclass
class _Cur:
    id: int
    t0: float
    pieces: list = field(default_factory=list)
    partial: str = ""
    last_partial: str = ""
    shown: bool = False
    t1: float = 0.0
    from_partial: bool = False
    open_tail: bool = False       # 最后一段被判成「话没说完」
    touched: float | None = None  # 最后一次有新字进来的时刻（墙上时钟；None = 下一次 tick 时补上）
    partial_a0: float = 0.0       # 现在这段临时字从哪开始（声音时间）
    raw_a0: float | None = None   # 识别给的最早起点（不按上一句的结尾截断）


@dataclass
class _Pending:
    seq: int
    t: float
    reason: str
    speech_end: float
    sent_wall: float
    flushed_wall: float | None = None


class SentenceBuilder:
    def __init__(self, next_id, pause_ms=400, merge_gap_ms=800, max_secs=12.0, max_chars=40,
                 flush_timeout=FLUSH_TIMEOUT, voiced_fn=None, lang: Lang = JA):
        self.next_id = next_id
        self.lang = lang
        self.voiced_fn = voiced_fn      # (t0, t1) -> 这段时间里人声的秒数；没给就用「上次收句以来的累计」
        self.wall: float | None = None
        self.flush_timeout = flush_timeout
        self.merge_extra = max(0.0, (merge_gap_ms - pause_ms) / 1000)
        self.merge_gap = merge_gap_ms / 1000
        self.max_secs = max_secs
        self.max_chars = max_chars
        self.cur: _Cur | None = None
        self.pending: deque[_Pending] = deque()
        self.hold: dict | None = None
        self.last_speech_start = -1.0
        self.last_close_t = 0.0
        self.voiced_total = 0.0
        self.voiced_at_close = 0.0
        self.t = 0.0

    # ---------- 小工具 ----------
    def busy(self) -> bool:
        """有定稿指令还没处理完（--fast 模式下这时先别喂新的声音）。"""
        return bool(self.pending)

    def idle(self) -> bool:
        return not self.pending and self.cur is None and self.hold is None

    def _text(self) -> str:
        c = self.cur
        return self.lang.join([*c.pieces, c.partial]) if c else ""

    def _ensure(self, a0: float) -> _Cur:
        if self.cur is None:
            t0 = self.last_speech_start if self.last_speech_start >= self.last_close_t else max(a0, self.last_close_t)
            self.cur = _Cur(id=self.next_id(), t0=t0, t1=t0)
        return self.cur

    def _show(self) -> list:
        c = self.cur
        text = self._text()
        if not text:
            return []
        c.shown = True
        return [("show", c.id, text, not c.partial)]

    def _close(self, reason: str) -> list:
        c = self.cur
        self.cur = None
        self.hold = None
        if c is None:
            return []
        text = self.lang.join(c.pieces)
        t1 = max(c.t1, c.t0)
        if self.voiced_fn is not None:
            # 按这句话自己的时间段去查人声，不借前后句的
            a = c.t0 if c.raw_a0 is None else min(c.t0, c.raw_a0)
            voiced = self.voiced_fn(a - VOICE_SLACK, t1 + VOICE_SLACK)
        else:
            voiced = self.voiced_total - self.voiced_at_close
        self.voiced_at_close = self.voiced_total
        self.last_close_t = max(self.last_close_t, c.t1)
        if not text:
            return [("drop", c.id)] if c.shown else []
        return [("close", Closed(id=c.id, text=text, t0=c.t0, t1=t1, voiced=voiced,
                                 from_partial=c.from_partial, fast_text=self.lang.join([c.last_partial]), reason=reason))]

    # ---------- 输入 ----------
    def on_speech_start(self, t: float) -> list:
        self.last_speech_start = t
        if self.cur:
            self.cur.touched = self.wall
        if self.hold and not self.pending and t <= self.hold["deadline"] + START_SLACK:
            self.hold = None       # 停顿内又开口了：接在同一条里
        return []

    def on_flush_sent(self, seq: int, t: float, reason: str, speech_end: float, wall: float) -> list:
        # 前面还有定稿指令没处理完时，这条是给「下一句」的：别拿它的结束时间去改现在这句
        if self.cur and not self.pending:
            self.cur.t1 = max(self.cur.t1, speech_end)
        self.pending.append(_Pending(seq, t, reason, speech_end, wall))
        return []

    def on_partial(self, text: str, a0: float, speech_recent: bool) -> list:
        text = text.strip()
        if not text:
            if self.cur and self.cur.partial:
                self.cur.partial = ""
                return self._show()
            return []
        if self.cur is None and not speech_recent:
            return []              # 纯音乐时苹果偶尔吐个「あ。」：没人声就不显示
        c = self._ensure(a0)
        c.partial = text
        c.partial_a0 = a0
        c.last_partial = text
        c.touched = self.wall
        return self._show()

    def on_final(self, text: str, a0: float, a1: float) -> list:
        text = text.strip()
        if not text:
            return []
        out: list = []
        # 这段字的起点已经在队首那条定稿指令之后：它是下一句的，先把上一句收掉再接
        # （定稿是按时间顺序回来的，所以上一句不会再有字来了）
        while self.pending and a0 >= self.pending[0].t - EDGE:
            p = self.pending.popleft()
            c = self.cur
            if c and c.partial and c.partial_a0 >= p.t - EDGE:
                c.partial = ""     # 这段临时字就是现在这段定稿字的「草稿」，不属于上一句：别当成上一句收掉
                if not c.pieces:
                    continue       # 上一句什么字都没有；手上这条本来就是下一句的，接着用（起止时间也是它自己的）
            out += self._segment_done(p)
        c = self._ensure(a0)
        c.touched = self.wall
        c.raw_a0 = a0 if c.raw_a0 is None else min(c.raw_a0, a0)
        if not c.pieces:
            # 定稿字带着准确的起点；临时字建句时记的起点可能偏晚
            c.t0 = min(c.t0, max(a0, self.last_close_t))
        if c.pieces and c.open_tail:
            # 上一段被判成「话没说完」才接到这里：把苹果自己补在它末尾的句号拿掉（只有日语会每段硬补）
            if self.lang.is_ja:
                c.pieces[-1] = c.pieces[-1].rstrip().rstrip("。")
            c.open_tail = False
        c.pieces.append(text)
        c.partial = ""
        if not self.pending:
            # 苹果自己主动定稿了一段
            c.t1 = max(c.t1, a1)
            joined = self.lang.join(c.pieces)
            ended = joined[-1:] in SENT_END if self.lang.is_ja else self.lang.ends_sentence(joined, more=True)
            if self.lang.units(joined) >= 12 and ended and self.hold is None:
                return out + self._show() + self._close("auto")
        return out + self._show()

    def on_flushed(self, seq: int, wall: float) -> list:
        # 识别进程是按顺序一个个定稿的：序号 ≤ seq 的都算回来了（哪怕中间有回执丢了）。
        # 不在这里直接弹掉，留给 tick 按顺序一个个收句，这样挨得很近的两句不会粘成一条。
        for p in self.pending:
            if p.seq <= seq and p.flushed_wall is None:
                p.flushed_wall = wall
        return []

    def _tail_is_mine(self, c: _Cur, p: _Pending) -> bool:
        """手上的临时字是不是这条定稿指令之前说的（是 = 属于这一句）。"""
        return bool(c.partial) and (not c.pieces or c.partial_a0 < p.t - EDGE)

    def tick(self, t: float, wall: float, voiced_total: float | None = None, speaking: bool = False) -> list:
        self.t = t
        self.wall = wall
        if voiced_total is not None:
            self.voiced_total = voiced_total
        out: list = []
        while self.pending:
            p = self.pending[0]
            if p.flushed_wall is None:
                if wall - p.sent_wall > self.flush_timeout:
                    out += self.abort("asr_timeout")
                    out.append(("asr_timeout",))
                break
            ready = wall >= p.flushed_wall + GRACE
            c = self.cur
            if ready and c and self._tail_is_mine(c, p):
                # 这一句还有临时字没等到定稿：多等一会儿，再不来就拿临时字顶上
                ready = wall >= p.flushed_wall + PARTIAL_WAIT
            if not ready:
                break
            self.pending.popleft()
            out += self._segment_done(p)
        if self.pending or out:
            return out
        c = self.cur
        if c and c.touched is None:
            c.touched = wall
        if self.hold:
            if t >= self.hold["deadline"] + START_SLACK:
                out += self._close("pause")
        elif c and not speaking and (c.pieces or c.partial) and wall - c.touched >= STALE_WAIT:
            # 苹果自己吐了一段字，但没有定稿指令会来收它（比如没被判成人声）：不能一直挂着。
            # 只收定稿字；临时字撤掉——它要是真话，定稿字之后会来，现在收了到时就重复了
            c.partial = ""
            out += self._show() + self._close("auto")
        return out

    def _segment_done(self, p: _Pending) -> list:
        c = self.cur
        if c is None:
            return []
        if not c.pieces and c.partial:
            # 定稿字一直没来：拿临时字顶上
            c.pieces.append(c.partial)
            c.partial = ""
            c.from_partial = True
        elif c.partial and c.partial_a0 < p.t - EDGE:
            # 前半句已有定稿、后半句的定稿没等到：后半句的临时字也要留下
            c.pieces.append(c.partial)
            c.partial = ""
        c.t1 = max(c.t1, p.speech_end)
        text = self.lang.join(c.pieces)
        if not text:
            return self._close(p.reason)
        if p.reason in ("force", "hard", "end"):
            return self._show() + self._close(p.reason)
        over = (c.t1 - c.t0) >= self.max_secs or self.lang.units(text) >= self.max_chars
        if looks_complete(text, lang=self.lang) or over or self.merge_extra <= 0:
            return self._show() + self._close(p.reason)
        c.open_tail = True
        deadline = p.speech_end + self.merge_gap
        if self.last_speech_start > p.speech_end and self.last_speech_start <= deadline + START_SLACK:
            return self._show()    # 已经又开口了：接着攒
        self.hold = {"deadline": deadline}
        return self._show()

    def abort(self, reason: str = "abort") -> list:
        """识别进程要重启 / 要停了：手上的东西能收就收。"""
        c = self.cur
        if c and self.pending:
            # 定稿指令是在这句建起来之前发的话，结束时间还没记上
            c.t1 = max(c.t1, max(p.speech_end for p in self.pending))
        self.pending.clear()
        if c and not c.pieces and c.partial:
            c.pieces.append(c.partial)
            c.partial = ""
            c.from_partial = True
        elif c and c.partial:
            # 前半句已有定稿、后半句只有临时字：后半句也要留下
            c.pieces.append(c.partial)
            c.partial = ""
        return self._close(reason)
