"""译文护栏。纯函数。"""
from __future__ import annotations

import re

from ..lang import has_cjk, plain, text_units

# 提示词里的小标题原样漏出来。要带着括号才算：正常译文里也会出现「背景信息」这几个字。
LEAK_WORDS = ("【背景信息】", "【待翻译文本】", "【前文】", "【当前句】", "术语表", "前文上下文：", "上一版译文：")
_KANA_RE = re.compile(r"[\u3041-\u3096\u30a1-\u30fa]")   # 平假名、片假名（不含长音符和中点）

OK = "ok"
RETRY = "retry"           # 去掉上文重翻一次
EMPTY = "empty"           # 中文行留空


def first_line(zh: str) -> str:
    for line in zh.strip().splitlines():
        line = line.strip()
        if line:
            return line.strip("\"“”「」")
    return ""


def has_kana(s: str) -> bool:
    return bool(_KANA_RE.search(s))


def too_long(ja: str, line: str) -> bool:
    return len(line) > max(3 * len(ja), 12)


def is_echo(src: str, line: str) -> bool:
    """模型没翻、把原文原样吐了回来。短的不算：「OK.」「BTS」本来就不用翻。"""
    # 数字比字母多的（电话号码、日期）原样留着是对的
    wordy = sum(c.isalpha() for c in src) > sum(c.isdigit() for c in src)
    return wordy and not has_cjk(line) and text_units(src) >= 6 and plain(src) == plain(line)


def stream_ok(ja: str, line: str) -> bool:
    """还在生成中的半截译文能不能先放到屏幕上（只做便宜的检查）。"""
    return not (has_kana(line) or too_long(ja, line) or any(w in line for w in LEAK_WORDS))


def clean_zh(line: str) -> str:
    """译文自己打转（同一小段连着重复 4 次以上）时只留一次。"""
    from ..filters import collapse_repeats
    return collapse_repeats(line)


def check(ja: str, zh: str, style: str = "hymt_stream", retried: bool = False, echo: bool = False) -> str:
    """看一版译文能不能用。retried = 这已经是重翻的那次了（每句最多重翻 1 次）。
    echo = 要不要查「原样吐回来」（日语不查：日语节目里整段英文歌词之类原样留着没问题）。"""
    raw = zh.strip()
    if not raw:
        if style == "generic":
            return EMPTY          # 通用模型输出空 = 它认为是乱码，不重翻
        return EMPTY if retried else RETRY
    structural = "\n" in raw or any(w in raw for w in LEAK_WORDS)
    line = first_line(raw)
    if structural and not retried:
        return RETRY
    if not line or any(w in line for w in LEAK_WORDS):
        return EMPTY
    if has_kana(line) or too_long(ja, line) or (echo and is_echo(ja, line)):
        return EMPTY if retried else RETRY
    return OK
