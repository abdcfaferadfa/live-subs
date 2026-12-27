"""realtime 档的文字处理：标点换全角、把字流切成句子、字幕条上一行显示什么、日中句子按时间配对。

全是纯逻辑，不碰网络和文件，方便单元测试。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

END_PUNCT = "。？！?!…"                 # 一句话的结尾
CLOSERS = "」』）)”’】》〉"              # 跟在句尾标点后面的引号、括号：还算这一句的
SOFT_BREAKS = "、，,；;：: 　"          # 句子太长时，可以在这些地方切
_HALF_TO_FULL = {",": "，", "?": "？", "!": "！", ";": "；", ":": "：", "(": "（", ")": "）"}


def _is_cjk(ch: str) -> bool:
    return "\u3040" <= ch <= "\u30ff" or "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


def normalize_punct(text: str) -> str:
    """半角标点换成全角（，？！；：（）），句号 . 只在中日文字后面才换成 。

    数字中间的 , : . 不动（1,000、12:30、3.5），英文单词后面的 . 也不动。
    """
    out = []
    n = len(text)
    for i, ch in enumerate(text):
        prev = text[i - 1] if i > 0 else ""
        nxt = text[i + 1] if i + 1 < n else ""
        if ch in ",:" and prev.isdigit() and nxt.isdigit():
            out.append(ch)
        elif ch in _HALF_TO_FULL:
            out.append(_HALF_TO_FULL[ch])
        elif ch == "." and prev and (_is_cjk(prev) or prev in "”’」』）") and not (nxt.isascii() and nxt.isalnum()) \
                and nxt != ".":
            out.append("。")
        else:
            out.append(ch)
    return "".join(out)


@dataclass
class Sentence:
    text: str
    t0: float          # 第一个字出来的时间（engine 的声音时间轴，秒）
    t1: float          # 最后一个字出来的时间


class StreamSplitter:
    """把「只增不改、一小段一小段来」的字流切成句子。

    切的规则：
      1. 遇到句尾标点（。？！?!…）或换行就收句；后面紧跟的引号、括号还算这一句；
      2. 一直没有句尾标点、超过 max_chars 个字：在最后一个逗号/顿号/空格处切；找不到就再等等，
         到 1.5 倍还没有就硬切；
      3. 半句话挂着 idle_close_secs 秒没有新字来：就当它说完了（tick 里做）。
    """

    def __init__(self, max_chars: int = 40, idle_close_secs: float = 4.0, settle_secs: float = 0.4):
        self.max_chars = max(8, int(max_chars))
        self.idle_close_secs = idle_close_secs
        self.settle_secs = settle_secs
        self._chars: list[str] = []
        self._times: list[float] = []
        self._pending_end = False       # 刚见到句尾标点，等一下看后面是不是还跟着引号
        self._last_feed = 0.0           # 最后一次来字的时刻（单调时钟）

    # ------------------------------------------------------------ 对外
    @property
    def partial(self) -> str:
        """还没收句的那半句（已经换好标点）。"""
        return normalize_punct("".join(self._chars)).strip()

    def feed(self, delta: str, t: float, now: float) -> list[Sentence]:
        out: list[Sentence] = []
        self._last_feed = now
        for ch in delta:
            if ch in "\r\n":
                self._close(out)
                continue
            if self._pending_end and ch not in END_PUNCT and ch not in CLOSERS:
                self._close(out)
            if not self._chars and (ch.isspace() or ch in END_PUNCT or ch in CLOSERS or ch in SOFT_BREAKS):
                continue                # 一句话不能以空格、标点开头
            self._chars.append(ch)
            self._times.append(t)
            if ch in END_PUNCT:
                self._pending_end = True
            elif not self._pending_end and len(self._chars) >= self.max_chars:
                self._cut_long(out)
        return out

    def tick(self, now: float) -> list[Sentence]:
        out: list[Sentence] = []
        if not self._chars:
            return out
        idle = now - self._last_feed
        if (self._pending_end and idle >= self.settle_secs) or idle >= self.idle_close_secs:
            self._close(out)
        return out

    def flush(self) -> list[Sentence]:
        out: list[Sentence] = []
        self._close(out)
        return out

    # ------------------------------------------------------------ 内部
    def _emit(self, upto: int, out: list[Sentence]):
        text = normalize_punct("".join(self._chars[:upto])).strip()
        if text and any(c.isalnum() for c in text):
            out.append(Sentence(text, self._times[0], self._times[upto - 1]))
        del self._chars[:upto]
        del self._times[:upto]
        while self._chars and (self._chars[0].isspace() or self._chars[0] in SOFT_BREAKS):
            del self._chars[0]
            del self._times[0]

    def _close(self, out: list[Sentence]):
        if self._chars:
            self._emit(len(self._chars), out)
        self._pending_end = False

    def _cut_long(self, out: list[Sentence]):
        n = len(self._chars)
        cut = -1
        for i in range(n - 1, self.max_chars // 3, -1):
            ch = self._chars[i]
            if ch in SOFT_BREAKS:
                # 数字中间的逗号不算（1,000）
                if ch in ",:" and self._chars[i - 1].isdigit() and i + 1 < n and self._chars[i + 1].isdigit():
                    continue
                cut = i + 1
                break
        if cut < 0 and n >= int(self.max_chars * 1.5):
            cut = n
        if cut > 0:
            self._emit(cut, out)


class RollingLine:
    """字幕条上的一行该显示什么：刚说完的几句 + 正在出的半句，太长就把最老的句子挤掉。"""

    def __init__(self, max_chars: int = 40, keep_secs: float = 8.0, min_show_secs: float = 2.5):
        self.max_chars = max_chars
        self.keep_secs = keep_secs
        self.min_show_secs = min_show_secs           # 刚收的那句至少显示这么久，不让下一句的半句太快把它挤掉
        self._closed: deque = deque(maxlen=8)        # (文字, 收句的时刻)

    def add(self, text: str, now: float):
        self._closed.append((text, now))

    def render(self, partial: str, now: float) -> tuple[str, bool]:
        """返回 (这一行的字, 是不是都已收句)。"""
        fresh = [(s, at) for s, at in self._closed if now - at <= self.keep_secs]
        items = [s for s, _ in fresh]
        if partial:
            items.append(partial)
        # 刚收的那句还没显示够 min_show_secs：它不能被后面的半句挤掉（等下一句也收句了，它就不是「刚收的」了）
        keep_last = bool(partial and fresh and now - fresh[-1][1] < self.min_show_secs)
        while len(items) > (2 if keep_last else 1) and sum(len(s) for s in items) > self.max_chars:
            items.pop(0)
        if keep_last and sum(len(s) for s in items) > self.max_chars:
            # 两样放不下：先把刚收的那句显示完整，半句只放得下的开头（放不下几个字就先不放），到时间再换成半句
            room = self.max_chars - len(items[0]) - 1
            items = [items[0], partial[:room] + "…"] if room >= 4 else [items[0]]
        out = ""
        for s in items:
            # 上一句没有标点结尾时，中间隔一个空格，免得两句粘在一起
            if out and out[-1] not in END_PUNCT and out[-1] not in CLOSERS and out[-1] not in "，、；：":
                out += " "
            out += s
        return out, not partial

    def clear(self):
        self._closed.clear()


class Pairer:
    """日语句和中文句按时间就近配对（给字幕记录用；屏幕显示不靠它）。

    两条字流没有官方的一一对应，只知道中文比日语晚 lag 秒左右。做法：
      * 每句中文收句后先等 wait 秒（让对应的日语句有机会先收句），然后在还没配上的日语句里
        找「开头、结尾各自和它差得最接近 lag 秒」的那句，平均偏差在 max_dist 秒以内才算配上；
      * 如果紧跟在后面的中文句和那句日语更配，就让给后面那句；
      * 配对只往后走：被跳过的日语句单独记（ja_only）；找不到日语的中文句单独记（zh_only）；
      * 日语句等了很久（wait + max_dist 秒）也没人来配，单独记。
    """

    def __init__(self, lag: float = 1.5, max_dist: float = 2.5, wait: float = 6.0):
        self.lag = lag
        self.max_dist = max_dist
        self.wait = wait
        self._ja: deque[Sentence] = deque()
        self._zh: deque[Sentence] = deque()

    def add(self, kind: str, s: Sentence):
        (self._ja if kind == "ja" else self._zh).append(s)

    def pending(self) -> int:
        return len(self._ja) + len(self._zh)

    def _cost(self, j: Sentence, z: Sentence) -> float:
        def f(d: float) -> float:
            # 中文不可能比它对应的日语早出来：早了就重罚，免得一句配错、后面全跟着错位
            return abs(d - self.lag) if d >= 0 else self.lag + 3 * -d
        return (f(z.t0 - j.t0) + f(z.t1 - j.t1)) / 2

    @staticmethod
    def _row(j: Sentence | None, z: Sentence | None) -> dict:
        first = j or z
        row = {"t0": round(first.t0, 2), "t1": round(first.t1, 2), "ja": j.text if j else "",
               "zh": z.text if z else "", "backend": "rt",
               "status": "ok" if (j and z) else ("ja_only" if j else "zh_only")}
        if z:
            row["zh_t0"] = round(z.t0, 2)
            row["zh_t1"] = round(z.t1, 2)
        return row

    def resolve(self, now_t: float, flush: bool = False) -> list[dict]:
        rows: list[dict] = []
        while self._zh:
            z = self._zh[0]
            if not flush and now_t - z.t1 < self.wait:
                break
            best, best_cost = -1, self.max_dist
            later = list(self._zh)[1:4]
            for i, j in enumerate(self._ja):
                c = self._cost(j, z)
                # 后面紧跟着的中文句如果和这句日语更配，就把它留给后面那句（不然一句配错，后面跟着错位）
                if c <= best_cost and not any(self._cost(j, z2) < c for z2 in later):
                    best, best_cost = i, c
            self._zh.popleft()
            if best < 0:
                rows.append(self._row(None, z))
                continue
            for _ in range(best):
                rows.append(self._row(self._ja.popleft(), None))
            rows.append(self._row(self._ja.popleft(), z))
        while self._ja:
            j = self._ja[0]
            # 还有中文句在等（上面的循环因为没等够而停下）：比它早很多的日语句才能先单独记
            limit = self.wait + self.max_dist
            if not flush and now_t - j.t1 < limit:
                break
            if not flush and self._zh and self._cost(j, self._zh[0]) <= self.max_dist:
                break
            rows.append(self._row(self._ja.popleft(), None))
        return rows
