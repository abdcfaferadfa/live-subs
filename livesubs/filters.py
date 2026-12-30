"""防乱字过滤。纯函数。"""
from __future__ import annotations

import re
import unicodedata

from .lang import JA, Lang, sentence_ends

_JA_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
SENT_END = "。？！?!"


def strip_punct(s: str) -> str:
    return "".join(ch for ch in s if unicodedata.category(ch)[0] not in "PZCS")


def has_japanese(s: str) -> bool:
    return bool(_JA_RE.search(s))


def collapse_repeats(s: str) -> str:
    """同一小段（2–10 个字）连着出现 4 次以上，只留一次。数字不动：100000000 不能变成 100。"""
    def once(m):
        unit = m.group(1)
        number = any(c.isdigit() for c in unit) and not any(c.isalpha() for c in unit)
        return m.group(0) if number else unit
    return re.sub(r"(.{2,10}?)\1{3,}", once, s)


def drop_reason(text: str, duration: float, voiced: float, recent: list[tuple[float, str]],
                now: float, lang: Lang = JA) -> str | None:
    """返回丢弃原因；None = 留下。

    recent：之前留下的句子 [(结束时间, 文本)]，新的在后。
    """
    core = strip_punct(text)
    question = text.strip()[-1:] in ("？?" if lang.is_ja else "？?؟")
    # 别的语言里一个字也能是一句话：韩语「네」、俄语「Я」、数字「5」。只有单个英文字母多半是杂音
    lone_ok = not lang.is_ja and len(core) == 1 and not (core.isascii() and core.isalpha())
    if len(core) < 2 and not lone_ok and not (len(core) == 1 and question):     # 「何？」「え？」这种一个字的问句是真话
        return "too_short"
    if lang.is_ja and not has_japanese(core):
        return "not_japanese"
    if voiced < 0.25:
        return "no_voice"
    if duration >= 1.0 and lang.units(core) / duration > 20:
        return "too_fast"
    if lang.units(core) <= 6 and voiced < 0.4:
        # 人声很短、又和刚才那句一模一样：多半是识别在打转。
        # 人声够长的不丢——10 秒里说两次「はい」是很平常的真话。
        for t_end, prev in recent[-2:]:
            if now - t_end <= 10 and strip_punct(prev) == core:
                return "repeat"
    return None


_KD = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_NOT_NUM_BEFORE = r"(?<![0-9０-９一二三四五六七八九十百千万])"
_TENS_RE = re.compile(_NOT_NUM_BEFORE + r"([二三四五六七八九])十([0-9])(?![0-9])")
_TEEN_RE = re.compile(_NOT_NUM_BEFORE + r"十([0-9])(?![0-9])")
_MIXED_RE = re.compile(_NOT_NUM_BEFORE + r"([二三四五六七八九])([0-9])(?![0-9])")
_MONTH_RE = re.compile(r"(?<![0-9])10([12])月")
_DAY_RE = re.compile(r"(?<=月)([123])0([1-9])日")


def normalize_numbers(s: str) -> str:
    """苹果识别偶尔把数字写成「汉字 + 阿拉伯数字」混在一起，改回正常写法再送去翻译。

    实测见过的：二十9年 → 29年，二1対20 → 21対20，102月 → 12月（「十二月」被写成 10 和 2）。
    只改这几种肯定是写错的样子，别的不碰。
    """
    s = _TENS_RE.sub(lambda m: f"{_KD[m.group(1)]}{m.group(2)}", s)
    s = _TEEN_RE.sub(lambda m: f"1{m.group(1)}", s)
    s = _MIXED_RE.sub(lambda m: f"{_KD[m.group(1)]}{m.group(2)}", s)
    s = _MONTH_RE.sub(lambda m: f"1{m.group(1)}月", s)

    def day(m):
        v = int(m.group(1)) * 10 + int(m.group(2))
        return f"{v}日" if v <= 31 else m.group(0)
    return _DAY_RE.sub(day, s)


# 以这些结尾的，多半话还没说完（助词、接续、连用形）
_OPEN_ENDINGS = ("は", "が", "を", "に", "へ", "と", "も", "で", "て", "や", "の", "し", "く", "ば",
                 "から", "ので", "のに", "けど", "けれど", "けれども", "たり", "って", "とか", "たら", "なら",
                 "ながら", "という", "その", "あの", "この", "まあ", "えー", "えーと", "あのー")
_KANJI_KATA_RE = re.compile(r"[\u3400-\u9fff\u30a1-\u30faー]$")


def looks_complete(text: str, min_chars: int = 10, lang: Lang = JA) -> bool:
    """像不像一句说完了的话。

    苹果识别每次定稿都会自己补一个「。」（实测 92–100% 的片段以句号结尾），所以光看标点没用，
    要看标点前面的词：以助词 / 接续词 / 名词结尾的，当作还没说完。
    判断错了代价很小：只是这一句的中文晚 0.4 秒。
    上面说的是日语；别的语言没有这个毛病，看句尾标点就行。
    """
    t = text.strip()
    if not lang.is_ja:
        return lang.units(t) >= min_chars and lang.ends_sentence(t)
    if len(t) < min_chars or t[-1:] not in SENT_END:
        return False
    if t[-1] in "？?":
        return True
    core = t.rstrip(SENT_END + "、，, ")
    if not core:
        return False
    if core.endswith(_OPEN_ENDINGS):
        return False
    if _KANJI_KATA_RE.search(core):
        return False               # 以名词（汉字 / 片假名）结尾：后面多半还有话
    return True


def split_long(text: str, over: int = 40, min_piece: int = 6, lang: Lang = JA) -> list[str]:
    """超过 over 个字且中间有句尾标点的，在标点处拆开，每条至少 min_piece 个字。"""
    text = text.strip()
    if not lang.is_ja:
        return _split_long_other(text, over, min_piece, lang)
    if len(text) <= over:
        return [text] if text else []
    parts, cur = [], ""
    for ch in text:
        cur += ch
        if ch in SENT_END:
            parts.append(cur)
            cur = ""
    if cur:
        parts.append(cur)
    out: list[str] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if out and len(out[-1]) < min_piece:
            out[-1] += p
        else:
            out.append(p)
    if len(out) > 1 and len(out[-1]) < min_piece:
        last = out.pop()
        out[-1] += last
    return out


def _split_long_other(text: str, over: int, min_piece: int, lang: Lang) -> list[str]:
    if lang.units(text) <= over:
        return [text] if text else []
    ends = sentence_ends(text)
    if not ends:
        return _halve(text, over, lang)
    out: list[str] = []
    a = 0
    for b in dict.fromkeys([*ends, len(text)]):
        p = text[a:b].strip()
        a = b
        if not p:
            continue
        # 太短的（"Yes."）并到旁边那条里
        if out and min(lang.units(out[-1]), lang.units(p)) < min_piece:
            out[-1] = lang.join([out[-1], p])
        else:
            out.append(p)
    # 单独一句就长到字幕条两行放不下（约 176 个字母）：也切成两半
    return [q for p in out for q in (_halve(p, over, lang) if lang.units(p) > over * 2 else [p])]


def _halve(text: str, over: int, lang: Lang) -> list[str]:
    """一个句尾标点都没有（苹果的「听写」识别器不给标点）：太长就在靠中间的逗号或空格处切成两半，
    不然字幕条两行放不下，句首会被砍掉。"""
    if lang.units(text) <= over * 1.5:
        return [text]
    mid = len(text) / 2
    for seps in (",،、，;；", " "):
        cuts = [i + 1 for i, ch in enumerate(text) if ch in seps and len(text) * 0.3 < i < len(text) * 0.7
                and not (text[i - 1].isdigit() and text[i + 1].isdigit())]          # 36,6 和 25,000 不能切
        if cuts:
            c = min(cuts, key=lambda i: abs(i - mid))
            return [text[:c].strip(), text[c:].strip()]
    return [text]
