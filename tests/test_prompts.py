import pytest

from livesubs.translate import prompts

CTX = [("一句目", "第一句"), ("二句目", "第二句")]


def test_hymt_with_context_matches_design():
    # 7B（local7b 档）用的官方格式：前文只放日语原句
    m = prompts.build("hymt", "今日はいい天気ですね。", CTX)
    assert m == [{"role": "user", "content": (
        "【背景信息】\n一句目\n二句目\n\n"
        "请结合背景信息将以下文本翻译为中文，注意只需要输出翻译后的结果，不要额外解释。\n\n"
        "【待翻译文本】\n今日はいい天気ですね。")}]


def test_hymt_without_context_matches_design():
    m = prompts.build("hymt", "今日はいい天気ですね。")
    assert m == [{"role": "user", "content":
                  "将以下文本翻译为中文，注意只需要输出翻译后的结果，不要额外解释：\n\n今日はいい天気ですね。"}]


def test_hymt_ignores_stream_only_arguments():
    # 7B 只出定稿：上一版译文、「进行中」这些是小模型格式才有的
    a = prompts.build("hymt", "今日は", CTX, prev_zh="今天", final=False)
    assert a == prompts.build("hymt", "今日は", CTX) and "上一版译文" not in a[0]["content"]


HEAD = ("【背景信息】\n这是实时语音字幕翻译：结合上下文与上一版译文，尽量沿用仍然正确的前缀；"
        "进行中可输出半句且不猜后文，本句结束时补全结尾。\n\n")
TAIL = "请结合背景信息将以下文本翻译为中文，注意只需要输出翻译后的结果，不要额外解释。\n\n【待翻译文本】\n"


def test_stream_full():
    m = prompts.build("hymt_stream", "今日はいい", CTX, prev_zh="今天", final=False)
    assert m[0]["content"] == (HEAD + "前文上下文：\n一句目\n二句目\n\n" + "上一版译文：\n今天\n\n"
                               + "状态：进行中\n\n" + TAIL + "今日はいい")


def test_stream_no_context_no_prev():
    m = prompts.build("hymt_stream", "今日はいい", final=False)
    assert m[0]["content"] == HEAD + "状态：进行中\n\n" + TAIL + "今日はいい"


def test_stream_final_state():
    m = prompts.build("hymt_stream", "今日はいい天気ですね。", CTX, final=True)
    assert m[0]["content"] == (HEAD + "前文上下文：\n一句目\n二句目\n\n" + "状态：本句结束\n\n" + TAIL
                               + "今日はいい天気ですね。")
    assert len(m) == 1 and m[0]["role"] == "user"


def test_generic():
    m = prompts.build("generic", "今日はいい天気ですね。", CTX)
    assert m[0]["role"] == "system"
    assert m[0]["content"].startswith("你是实时字幕翻译。输入是日语语音识别的结果")
    assert m[0]["content"].endswith("- 如果当前句是无意义的乱码，输出空。")
    assert m[1] == {"role": "user", "content":
                    "【前文】\n一句目 ⇒ 第一句\n二句目 ⇒ 第二句\n\n【当前句】\n今日はいい天気ですね。"}
    m = prompts.build("generic", "こんにちは")
    assert m[1]["content"] == "【当前句】\nこんにちは"


def test_unknown_style():
    with pytest.raises(ValueError):
        prompts.build("nope", "x")


def test_generic_prompt_names_the_language():
    ja, en = (prompts.build("generic", "x", lang=n)[0]["content"] for n in ("日语", "英语"))
    assert "输入是日语语音识别" in ja and en == ja.replace("日语", "英语")
    assert prompts.build("generic", "x")[0]["content"] == ja


def test_phone_numbers_and_dates_are_not_echoes():
    from livesubs.translate import guards
    assert not guards.is_echo("2026-12-30 12:30", "2026-12-30 12:30")
    assert guards.is_echo("We really need to talk.", "We really need to talk.")


def test_short_untranslated_sentences_are_echoes():
    from livesubs.translate import guards
    for s in ("How are you?", "Are you sure?", "See you later."):
        assert guards.is_echo(s, s)
    assert not guards.is_echo("123-456-7890", "123-456-7890") and not guards.is_echo("OK.", "OK.")
