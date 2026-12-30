"""听什么语言：语言表，加上和语言有关的文字规则（字数怎么算、怎么拼接、哪里算句尾）。纯逻辑，不碰 IO。

日语走原来的规则（逐字不变）；别的语言走这里的通用规则。
「没有标点就少切一刀」没坏处，切错了才有坏处——拿不准的地方一律不切。
"""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

LETTERS_PER_UNIT = 2.2      # 大约 2.2 个字母的宽度 / 信息量等于 1 个日语字
_HANGUL_RE = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")

STRONG_ENDS = "。？！?!।۔؟"     # 见到就是句尾
SOFT_ENDS = ".…"               # 还要看前后文：8.5、Dr.、3. Oktober 都不是句尾
CLOSERS = "」』）)”’】》〉\"'"    # 紧跟在句尾标点后面的引号、括号：还算这一句的
# 后面的点不是句尾的缩写。只收不会和普通词撞的：sig（瑞典语「自己」）、mar（西班牙语「海」）这类不能收
_ABBREVS = {"dr", "mr", "mrs", "ms", "st", "vs", "prof", "sen", "gov", "gen", "rep", "lt", "capt", "sgt",
            "sr", "sra", "srta", "ee", "uu", "ca", "bzw", "mme", "mlle", "डॉ", "प्रो", "ดร"}
# 后面紧跟数字时才算缩写：No. 5、Jan. 6
_NUM_ABBREVS = {"no", "nr", "art", "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec"}
_JUNK_HEAD_RE = re.compile(r"^[\s.,;:!?…]*?(?=(?<!\.)\.\d|[^\s.,;:!?…])")        # .5 的点不是碎渣
_NUM_TAIL_RE = re.compile(r"[.,]\d")


def has_cjk(s: str) -> bool:
    return bool(_CJK_RE.search(s))


def has_hangul(s: str) -> bool:
    return bool(_HANGUL_RE.search(s))


def text_units(s: str) -> int:
    """按内容估：这段（不是日语的）字相当于多少个日语字。韩文一个字算一个。"""
    return len(s) if has_hangul(s) or has_cjk(s) else math.ceil(len(s) / LETTERS_PER_UNIT)


def sentence_ends(text: str, more: bool = False) -> list[int]:
    """每个句尾的位置（切片下标，已经把后面跟着的引号括号算进来）。more = 后面还会有字来（字流没完）。"""
    out = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] not in STRONG_ENDS and text[i] not in SOFT_ENDS:
            i += 1
            continue
        j = i
        while j < n and (text[j] in STRONG_ENDS or text[j] in SOFT_ENDS):
            j += 1                          # 连着的 ?! 和 ... 算一个句尾
        run = text[i:j]
        while j < n and text[j] in CLOSERS:
            j += 1
        if _is_end(text, i, j, run, more):
            out.append(j)
        i = j
    return out


def _is_end(text: str, i: int, j: int, run: str, more: bool) -> bool:
    rest = text[j:].lstrip()
    if rest:
        if not text[j].isspace() and not any(c in "。？！।۔" for c in run):
            return False                    # 8.5、U.S、Yahoo!s：后面紧贴着别的字
        if rest[0].islower() or rest[0] == "»":
            return False                    # 后面是小写字母 / 法语的右引号：话还没完（p.m. on Friday）
    if run != ".":
        return True
    word = (text[:i].split()[-1:] or [""])[0].lstrip("([{“‘\"'¿¡«$€£¥₩")
    if word.casefold() in _ABBREVS:
        return False
    if not rest:
        if not more:
            return True
        if word[-1:].isdigit():
            return False                    # 停在「8.」：后面多半是小数
    if len(word) <= 2 and word.isdigit():
        return False                        # 3. Oktober
    if len(word) == 1 and word.isalpha() and not has_hangul(word) and not has_cjk(word):
        return False                        # J. Smith、и т. д.、د. أحمد（韩语的「네.」是一句话，照样算句尾）
    if "." in word and any(c.isalpha() for c in word):
        return False                        # p.m.、U.S.
    return not (word.casefold() in _NUM_ABBREVS and rest[:1].isdigit())


@dataclass(frozen=True)
class Lang:
    code: str
    name: str                # 中文名，给提示词和提示文字用
    locale: str              # 苹果识别用的写法
    spaced: bool = True      # 词（或短语）之间有没有空格

    @property
    def is_ja(self) -> bool:
        return self.code == "ja"

    def units(self, s: str) -> int:
        """相当于多少个日语字。配置里「几个字」的门槛都是按日语定的，别的语言换算后再比。"""
        return text_units(s) if self.spaced else len(s)

    def join(self, parts: list[str]) -> str:
        """把几段识别结果拼成一条，顺便清理空格。"""
        if not self.spaced:
            return clean_ja("".join(parts))
        out = ""
        for p in parts:
            if out[-1:].isdigit() and _NUM_TAIL_RE.match(p.lstrip()):
                # 「8」+「.5 dollars」：数字被切在两段里，中间不能有空格。
                # 反过来「10.」+「5 are broken」不能连：多半是两句话（实测苹果会把整个金额放在同一段里）
                out += " ".join(p.split())
            elif p := clean_spaced(p):
                out += (" " if out else "") + p
        return out

    def ends_sentence(self, s: str, more: bool = False) -> bool:
        s = s.rstrip()
        return bool(s) and sentence_ends(s, more)[-1:] == [len(s)]


_JA_SPACE_RE = re.compile(r"(?<=[^\x00-\x7f])\s+|\s+(?=[^\x00-\x7f])")


def clean_ja(s: str) -> str:
    """苹果会在日文中间夹空格（「ですか ？」），去掉。"""
    return _JA_SPACE_RE.sub("", s.strip())


def clean_spaced(s: str) -> str:
    """连着的空白并成一个；去掉苹果在一段开头留下的标点碎渣（「. 」「,.... 」）。"""
    s = " ".join(s.split())
    return _JUNK_HEAD_RE.sub("", s, count=1) if any(c.isalnum() for c in s) else ""


def plain(s: str) -> str:
    """只留字母和数字、不分大小写：比较两段话是不是同一段时用。"""
    return "".join(c for c in s if unicodedata.category(c)[0] in "LNM").casefold()


JA = Lang("ja", "日语", "ja-JP", spaced=False)

_TABLE = [
    JA,
    Lang("yue", "粤语", "yue-CN", spaced=False),
    Lang("en", "英语", "en-US"), Lang("ko", "韩语", "ko-KR"), Lang("fr", "法语", "fr-FR"),
    Lang("de", "德语", "de-DE"), Lang("es", "西班牙语", "es-ES"), Lang("it", "意大利语", "it-IT"),
    Lang("pt", "葡萄牙语", "pt-BR"), Lang("ru", "俄语", "ru-RU"), Lang("ar", "阿拉伯语", "ar-SA"),
    Lang("th", "泰语", "th-TH"), Lang("vi", "越南语", "vi-VN"), Lang("id", "印尼语", "id-ID"),
    Lang("ms", "马来语", "ms-MY"), Lang("tr", "土耳其语", "tr-TR"), Lang("nl", "荷兰语", "nl-NL"),
    Lang("pl", "波兰语", "pl-PL"), Lang("uk", "乌克兰语", "uk-UA"), Lang("cs", "捷克语", "cs-CZ"),
    Lang("sk", "斯洛伐克语", "sk-SK"), Lang("hu", "匈牙利语", "hu-HU"), Lang("ro", "罗马尼亚语", "ro-RO"),
    Lang("hr", "克罗地亚语", "hr-HR"), Lang("el", "希腊语", "el-GR"), Lang("da", "丹麦语", "da-DK"),
    Lang("sv", "瑞典语", "sv-SE"), Lang("nb", "挪威语", "nb-NO"), Lang("fi", "芬兰语", "fi-FI"),
    Lang("ca", "加泰罗尼亚语", "ca-ES"), Lang("he", "希伯来语", "he-IL"), Lang("hi", "印地语", "hi-IN"),
    Lang("bn", "孟加拉语", "bn-IN"), Lang("gu", "古吉拉特语", "gu-IN"), Lang("kn", "卡纳达语", "kn-IN"),
    Lang("ml", "马拉雅拉姆语", "ml-IN"), Lang("mr", "马拉地语", "mr-IN"), Lang("ne", "尼泊尔语", "ne-IN"),
    Lang("or", "奥里亚语", "or-IN"), Lang("pa", "旁遮普语", "pa-IN"), Lang("ta", "泰米尔语", "ta-IN"),
    Lang("te", "泰卢固语", "te-IN"), Lang("ur", "乌尔都语", "ur-IN"),
]
LANGS = {x.code: x for x in _TABLE}
_BY_NAME = {x.name: x for x in _TABLE}
_ALIASES = {"no": "nb", "iw": "he", "in": "id", "jp": "ja", "kr": "ko"}
_LOCALE_RE = re.compile(r"^([a-z]{2,3})(?:[-_]([a-z]{2}|\d{3}))?$", re.IGNORECASE)


def resolve(s: str) -> Lang:
    """「en」「en-GB」「en_gb」「英语」都认。不认识、或者本来就是中文时抛 ValueError（内容能直接给用户看）。"""
    s = s.strip()
    if s in _BY_NAME:
        return _BY_NAME[s]
    m = _LOCALE_RE.match(s)
    code = m.group(1).lower() if m else ""
    code = _ALIASES.get(code, code)
    region = (m.group(2) or "").upper() if m else ""
    if (code, region) in (("zh", "HK"), ("zh", "MO")):
        return Lang("yue", "粤语", "zh-HK", spaced=False)      # 苹果的 zh-HK 说的就是香港粤语
    if code in ("zh", "cmn") or s in ("中文", "普通话", "国语"):
        raise ValueError("原文已经是中文，不用翻译（粤语请写 yue）")
    if code not in LANGS:
        raise ValueError(f"不认识这种语言：{s}。运行 livesubs langs 看能用哪些，例如 en（英语）、ko（韩语）、fr（法语）")
    lang = LANGS[code]
    if region:
        return Lang(lang.code, lang.name, f"{code}-{region}", lang.spaced)
    return lang
