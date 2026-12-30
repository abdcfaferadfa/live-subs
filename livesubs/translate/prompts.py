"""三套提示词：hymt（Hy-MT3-7B 官方格式）、hymt_stream（Hy-MT3-1.8B-StreamRevise）、generic（GPT 等通用模型）。

文字和 DESIGN.md 3.5 节逐字一致，是实测时用的格式，不要随手改。
"""
from __future__ import annotations

HYMT_WITH_CTX = "【背景信息】\n{ctx}\n\n请结合背景信息将以下文本翻译为中文，注意只需要输出翻译后的结果，不要额外解释。\n\n【待翻译文本】\n{ja}"
HYMT_NO_CTX = "将以下文本翻译为中文，注意只需要输出翻译后的结果，不要额外解释：\n\n{ja}"

STREAM_HEAD = "【背景信息】\n这是实时语音字幕翻译：结合上下文与上一版译文，尽量沿用仍然正确的前缀；进行中可输出半句且不猜后文，本句结束时补全结尾。\n\n"
STREAM_CTX = "前文上下文：\n{ctx}\n\n"
STREAM_PREV = "上一版译文：\n{prev}\n\n"
STREAM_TAIL = "状态：{state}\n\n请结合背景信息将以下文本翻译为中文，注意只需要输出翻译后的结果，不要额外解释。\n\n【待翻译文本】\n{ja}"

GENERIC_SYSTEM = """你是实时字幕翻译。输入是{lang}语音识别的结果，可能有同音错字、缺标点、人名店名写错。
请结合前文把【当前句】翻成自然、口语化的简体中文字幕：
- 明显是识别错误的词，按上下文猜出原意再翻；
- 人名、店名、术语和前文译法保持一致；
- 只输出译文，一行，不要解释，不要加引号；
- 如果当前句是无意义的乱码，输出空。"""
GENERIC_USER_CTX = "【前文】\n{ctx}\n\n【当前句】\n{ja}"
GENERIC_USER_NO_CTX = "【当前句】\n{ja}"


def build(style: str, ja: str, ctx: list[tuple[str, str]] | None = None, prev_zh: str | None = None,
          final: bool = True, lang: str = "日语") -> list[dict]:
    """ctx：前面的句子 [(原文, 中文)]，旧的在前。lang：原文是什么语言（中文名）。返回 chat messages。

    Hy-MT3 的两套官方格式里没有「原文是什么语言」这一项，换语言不用改。
    """
    ctx = ctx or []
    if style == "hymt":
        if ctx:
            u = HYMT_WITH_CTX.format(ctx="\n".join(j for j, _ in ctx), ja=ja)
        else:
            u = HYMT_NO_CTX.format(ja=ja)
        return [{"role": "user", "content": u}]
    if style == "hymt_stream":
        u = STREAM_HEAD
        if ctx:
            u += STREAM_CTX.format(ctx="\n".join(j for j, _ in ctx))
        if prev_zh:
            u += STREAM_PREV.format(prev=prev_zh)
        u += STREAM_TAIL.format(state="本句结束" if final else "进行中", ja=ja)
        return [{"role": "user", "content": u}]
    if style == "generic":
        if ctx:
            u = GENERIC_USER_CTX.format(ctx="\n".join(f"{j} ⇒ {z}" for j, z in ctx), ja=ja)
        else:
            u = GENERIC_USER_NO_CTX.format(ja=ja)
        return [{"role": "system", "content": GENERIC_SYSTEM.format(lang=lang)}, {"role": "user", "content": u}]
    raise ValueError(f"不认识的 prompt_style：{style}")
