import re

from livesubs.rt_text import Pairer, RollingLine, Sentence, StreamSplitter, normalize_punct


def feed_all(sp, deltas, t0=0.0, step=0.2):
    out, t = [], t0
    for d in deltas:
        t += step
        out += sp.feed(d, t, now=t)
    return out


# ---------------------------------------------------------------- 标点
def test_punct_half_to_full():
    assert normalize_punct("呃,您住在哪里?") == "呃，您住在哪里？"
    assert normalize_punct("太好了!真的;是(这样):对") == "太好了！真的；是（这样）：对"


def test_punct_keeps_numbers_and_english():
    assert normalize_punct("一共1,000日元,12:30出发") == "一共1,000日元，12:30出发"
    assert normalize_punct("涨了3.5倍.") == "涨了3.5倍。"
    assert normalize_punct("用的是U.S.标准") == "用的是U.S.标准"
    assert normalize_punct("WebTV, OK") == "WebTV， OK"


def test_punct_japanese_untouched():
    assert normalize_punct("道光さん、もともと阿蘇市のご出身ですか?") == "道光さん、もともと阿蘇市のご出身ですか？"


# ---------------------------------------------------------------- 切句
def test_split_on_end_punct_inside_delta():
    sp = StreamSplitter()
    out = feed_all(sp, ["今日は", "いい天気", "ですね。でも", "寒い"])
    assert [s.text for s in out] == ["今日はいい天気ですね。"]
    assert sp.partial == "でも寒い"
    assert out[0].t0 == 0.2 and abs(out[0].t1 - 0.6) < 1e-9


def test_split_waits_for_closing_quote():
    sp = StreamSplitter()
    out = feed_all(sp, ["他说“", "走吧。", "”", "然后"])
    assert [s.text for s in out] == ["他说“走吧。”"]
    assert sp.partial == "然后"


def test_split_end_punct_settles_on_tick():
    sp = StreamSplitter(settle_secs=0.4)
    assert sp.feed("请多关照。", 1.0, now=10.0) == []        # 先不收：后面可能还跟着引号
    assert sp.tick(10.2) == []
    out = sp.tick(10.5)
    assert [s.text for s in out] == ["请多关照。"] and sp.partial == ""


def test_split_half_width_and_newline():
    sp = StreamSplitter()
    out = feed_all(sp, ["真的吗?", "是的!\n", "好"])
    assert [s.text for s in out] == ["真的吗？", "是的！"]


def test_split_leading_space_and_stray_punct_dropped():
    sp = StreamSplitter()
    out = feed_all(sp, [" 今月", "の。", " ", "。", " よろしく。", "x"])
    assert [s.text for s in out] == ["今月の。", "よろしく。"]


def test_split_long_cuts_at_last_comma():
    sp = StreamSplitter(max_chars=20)
    text = "非常に明るいイメージがあるんですが、皆さんの反響と言いますか"
    out = feed_all(sp, list(text))
    assert [s.text for s in out] == ["非常に明るいイメージがあるんですが、"]
    assert sp.partial == "皆さんの反響と言いますか"


def test_split_long_without_any_break_hard_cuts_at_1_5x():
    sp = StreamSplitter(max_chars=10)
    out = feed_all(sp, list("あ" * 40))
    assert [len(s.text) for s in out] == [15, 15]


def test_split_number_comma_is_not_a_break():
    sp = StreamSplitter(max_chars=12)
    out = feed_all(sp, list("价格一共是123,456日元左右吧"))
    assert all("123,456" in s.text or "123" not in s.text for s in out)


def test_split_idle_close_and_flush():
    sp = StreamSplitter(idle_close_secs=6.0)
    sp.feed("まあ一番楽しいなって", 5.0, now=100.0)
    assert sp.tick(104.0) == []                              # 句子中间停 4 秒不算完
    out = sp.tick(106.1)
    assert [s.text for s in out] == ["まあ一番楽しいなって"]
    sp.feed("最后半句", 9.0, now=200.0)
    assert [s.text for s in sp.flush()] == ["最后半句"] and sp.flush() == []


# ---------------------------------------------------------------- 字幕条的一行
def test_rolling_line_keeps_recent_and_trims_oldest():
    ln = RollingLine(max_chars=12, keep_secs=8)
    ln.add("第一句话。", 0)
    ln.add("第二句话。", 1)
    assert ln.render("", 2) == ("第一句话。第二句话。", True)
    assert ln.render("第三句正在", 2) == ("第二句话。第三句正在", False)     # 太长：挤掉最老的
    assert ln.render("", 9.5) == ("", True)                                   # 过了 8 秒：不再显示
    assert ln.render("一句特别特别特别长的半句话还没完", 4)[0] == "一句特别特别特别长的半句话还没完"


def test_rolling_line_just_closed_sentence_is_not_pushed_out_too_fast():
    ln = RollingLine(max_chars=12, keep_secs=8, min_show_secs=2.5)
    ln.add("第一句话。", 0)
    ln.add("第二句话。", 1)
    long_partial = "一句特别特别特别长的半句话还没完"
    # 第二句才收了 1 秒：它要留着，半句只放得下的开头
    assert ln.render(long_partial, 2) == ("第二句话。一句特别特别…", False)
    # 满 2.5 秒了：让给半句
    assert ln.render(long_partial, 3.6)[0] == long_partial
    # 下一句也收句了：第二句不再是「刚收的」，可以马上被挤掉
    ln.add("第三句也说完了啊。", 2.2)
    assert ln.render("第四句", 2.3)[0] == "第三句也说完了啊。第四句"
    # 刚收的那句自己就快占满一行：半句先不放
    ln2 = RollingLine(max_chars=12, min_show_secs=2.5)
    ln2.add("这一句有十个字啊。", 0)
    assert ln2.render("后面的半句很长很长", 1)[0] == "这一句有十个字啊。"


def test_rolling_line_space_between_unpunctuated():
    ln = RollingLine(max_chars=40)
    ln.add("はい", 0)
    assert ln.render("そうです", 1)[0] == "はい そうです"


# ---------------------------------------------------------------- 配对
def S(text, t0, t1):
    return Sentence(text, t0, t1)


def test_pair_basic_lag():
    p = Pairer(lag=1.5, wait=6)
    p.add("ja", S("まずお名前を。", 9.8, 13.6))
    p.add("zh", S("首先请说名字。", 11.6, 14.6))
    assert p.resolve(now_t=16.0) == []                       # 还没等够
    rows = p.resolve(now_t=21.0)
    assert len(rows) == 1 and rows[0]["status"] == "ok"
    assert rows[0]["ja"] == "まずお名前を。" and rows[0]["zh"] == "首先请说名字。"
    assert (rows[0]["t0"], rows[0]["t1"], rows[0]["zh_t0"], rows[0]["zh_t1"]) == (9.8, 13.6, 11.6, 14.6)
    assert p.pending() == 0


def test_pair_unmatched_recorded_alone():
    p = Pairer(lag=1.5, max_dist=2.5, wait=6)
    p.add("ja", S("はい。", 10.0, 10.5))                       # 没有对应的中文
    p.add("ja", S("今年で5年目ですね。", 30.0, 32.0))
    p.add("zh", S("今年是第五年。", 31.4, 33.5))
    p.add("zh", S("拿得挺稳。", 60.0, 60.6))                   # 没有对应的日语
    rows = p.resolve(now_t=100.0)
    assert [(r["status"], r["ja"], r["zh"]) for r in rows] == [
        ("ja_only", "はい。", ""), ("ok", "今年で5年目ですね。", "今年是第五年。"), ("zh_only", "", "拿得挺稳。")]
    assert "zh_t0" not in rows[0] and rows[2]["t0"] == 60.0


def test_pair_one_miss_does_not_shift_everything():
    """同一句话说了两遍、只配上一遍：后面的句子不能跟着全部错一位。"""
    p = Pairer()
    for s in [S("よろしくお願いします。", 7.2, 7.6), S("よろしくお願いします。", 8.4, 8.6),
              S("まずお名前と年齢を教えてください。", 9.8, 13.6), S("道光直樹、26歳です。", 13.6, 15.2)]:
        p.add("ja", s)
    for s in [S("请多关照。", 9.6, 10.4), S("请多关照。", 10.6, 11.4),
              S("首先，请告诉我们您的名字和年龄。", 11.6, 14.6), S("呃，堂满直树，26岁。", 14.6, 17.2)]:
        p.add("zh", s)
    rows = p.resolve(0, flush=True)
    pairs = {(r["ja"], r["zh"]) for r in rows if r["status"] == "ok"}
    assert ("まずお名前と年齢を教えてください。", "首先，请告诉我们您的名字和年龄。") in pairs
    assert ("道光直樹、26歳です。", "呃，堂满直树，26岁。") in pairs


def test_pair_leaves_ja_for_a_better_later_zh():
    """真连测试里出过的错：第二个「请多关照」抢走了「まずお名前…」，真正的译文反而落单。"""
    p = Pairer()
    for s in [S("よろしくお願いします。", 7.2, 7.6), S("よろしくお願いします。", 8.4, 8.6),
              S("まずお名前と年齢を教えてください。", 9.8, 12.4)]:
        p.add("ja", s)
    for s in [S("请多关照。", 10.0, 10.8), S("请多关照。", 11.0, 11.8), S("首先，请告诉我们您的姓名和年龄。", 12.0, 14.8)]:
        p.add("zh", s)
    rows = p.resolve(0, flush=True)
    assert ("まずお名前と年齢を教えてください。", "首先，请告诉我们您的姓名和年龄。") in {(r["ja"], r["zh"]) for r in rows}
    assert sorted(r["status"] for r in rows) == ["ja_only", "ok", "ok", "zh_only"]


def test_pair_flush_writes_everything():
    p = Pairer()
    p.add("ja", S("a", 1, 2))
    p.add("zh", S("b", 100, 101))
    rows = p.resolve(0, flush=True)
    assert sorted(r["status"] for r in rows) == ["ja_only", "zh_only"] and p.pending() == 0


def test_srt_keeps_zh_only_rows():
    from livesubs.recorder import jsonl_to_srt
    srt = jsonl_to_srt([{"id": 1, "t0": 1.0, "t1": 2.0, "ja": "", "zh": "只有中文。", "status": "zh_only"},
                        {"id": 2, "t0": 5.0, "t1": 6.0, "ja": "日本語。", "zh": "日语。", "status": "ok"}])
    assert "1\n00:00:01,000 --> 00:00:04,000\n只有中文。\n" in srt and "日本語。\n日语。" in srt


def feed_words(sp, text):
    out, t = [], 0.0
    for w in re.findall(r"\s*\S+", text):
        t += 0.3
        out += sp.feed(w, t, t)
    return [s.text for s in out + sp.flush()]


def west(**kw):
    return StreamSplitter(44, source=True, west=True, **kw)


def test_english_source_sentences():
    text = 'I slept 8.5 hours. "Are you okay?" he asked. Ask Dr. Smith at 8 p.m. today. Really?! Yes, 1,000 times.'
    assert feed_words(west(), text) == ["I slept 8.5 hours.", '"Are you okay?" he asked.',
                                        "Ask Dr. Smith at 8 p.m. today.", "Really?!", "Yes, 1,000 times."]


def test_other_scripts_source_sentences():
    assert feed_words(west(), "नमस्ते। आज मौसम अच्छा है। और") == ["नमस्ते।", "आज मौसम अच्छा है।", "और"]
    assert feed_words(west(), "كيف حالك؟ أنا بخير. شكرا") == ["كيف حالك؟", "أنا بخير.", "شكرا"]
    assert feed_words(west(), "네. 알겠어요. 고마워요") == ["네.", "알겠어요.", "고마워요"]


def test_decimal_split_across_deltas_and_pause():
    sp = west(settle_secs=0.4)
    sp.feed("I slept 8.", 1.0, 1.0)
    assert sp.tick(2.0) == []                       # 停在「8.」：后面多半是小数
    assert [s.text for s in sp.feed("5 hours. ", 2.1, 2.1) + sp.tick(2.6)] == ["I slept 8.5 hours."]


def test_long_english_is_cut_at_comma_not_last_word():
    s = "The company said on Monday that it would close three factories in Europe, and that the new products will follow later"
    parts = feed_words(west(), s)
    assert parts[0].endswith("Europe,") and " ".join(parts) == s


def test_source_language_is_learned_and_unlearned():
    sp = StreamSplitter(44, source=True)
    assert feed_words(sp, "Let's go! 行きましょう。OK!") == ["Let's go！", "行きましょう。", "OK！"] and not sp.west
    feed_words(sp, "Good morning everyone, how are you? I want to talk about sleep today.")
    assert sp.west
    assert feed_words(sp, "Fine, thanks. Bye.") == ["Fine, thanks.", "Bye."]
    assert feed_words(sp, "今日はいい天気ですね,はい。") == ["今日はいい天気ですね，はい。"] and not sp.west
    zh = StreamSplitter(34)                         # 中文那一路永远不切
    feed_words(zh, "Good morning everyone, how are you? I want to talk about sleep today.")
    assert not zh.west


def test_rolling_line_english_spaces_and_width():
    ln = RollingLine(max_chars=66)
    for i, s in enumerate(["Really?", "Yes!", "I think so."]):
        ln.add(s, i * 0.1)
    assert ln.render("", 1.0, west=True)[0] == "Really? Yes! I think so."
    ln = RollingLine(max_chars=66, min_show_secs=2.5)
    ln.add("a" * 97, 0.0)
    assert "next sentence" in ln.render("next sentence", 0.5, west=True)[0]      # 97 个字母只算 45 个字，放得下


def test_mixed_languages_do_not_depend_on_how_text_is_chunked():
    """审查时找到的坏例子：换语言、小数、缩写。同一段话不管怎么切碎送来，结果都要一样。"""
    import random
    cases = [
        ("Good morning everyone, thank you for coming today. How are you? 今日はいい天気ですね。はい、そうです。", False,
         ["Good morning everyone, thank you for coming today.", "How are you?", "今日はいい天気ですね。", "はい、そうです。"]),
        ("Please tell me honestly my friend, is that OK?「はい、大丈夫です。」", False,
         ["Please tell me honestly my friend, is that OK?", "「はい、大丈夫です。」"]),
        ("I agree. 日本語です。", True, ["I agree.", "日本語です。"]),
        ("I agree. Next topic. We are translating a very long sentence. Done.", False,
         ["I agree.", "Next topic.", "We are translating a very long sentence.", "Done."]),
        ("안녕하세요. 어제 美 대통령이 말했습니다. 중요한 회담입니다.", True,
         ["안녕하세요.", "어제 美 대통령이 말했습니다.", "중요한 회담입니다."]),
        ("It works. .5 percent is small. It was on Jan. 6 last year. « Ça va ? » demande-t-il. Oui.", True,
         ["It works.", ".5 percent is small.", "It was on Jan. 6 last year.", "« Ça va ? » demande-t-il.", "Oui."]),
        ("You owe 123.45 dollars. Sen. Warren said $8.5 million. Fine.", True,
         ["You owe 123.45 dollars.", "Sen. Warren said $8.5 million.", "Fine."]),
    ]
    for text, west_on, want in cases:
        for seed in range(20):
            r, sp, out, i, now = random.Random(seed), StreamSplitter(44, 6.0, source=True, west=west_on), [], 0, 0.0
            while i < len(text):
                n = r.randint(1, 4)
                out += sp.feed(text[i:i + n], now, now)
                i, now = i + n, now + 0.05
            out += sp.tick(now + 7)
            assert [s.text for s in out] == want, seed


def test_rolling_line_keeps_a_space_after_english_question():
    rl = RollingLine(60, 8.0)
    for i, t in enumerate(("Really?", "Yes!")):
        rl.add(t, 0.1 * i)
    assert rl.render("今日は", 0.5)[0] == "Really? Yes! 今日は"


def test_thousands_with_spaces_are_not_cut():
    s = ("Le rapport que le ministre a présenté ce soir au parlement chiffre le montant des dépenses à 1{}000 euros "
         "pour chaque famille du pays.")
    for sp in (" ", "\u00a0", "\u202f"):
        w = StreamSplitter(44, 6.0, source=True, west=True)
        out = []
        for ch in s.format(sp):
            out += w.feed(ch, 0.0, 0.0)
        out += w.flush()
        assert len(out) > 1 and any("1 000" in x.text for x in out)
