from livesubs import filters
from livesubs.lang import resolve


def test_too_short():
    assert filters.drop_reason("あ。", 0.5, 0.5, [], 10) == "too_short"
    assert filters.drop_reason("はい。", 0.5, 0.5, [], 10) is None


def test_not_japanese():
    assert filters.drop_reason("Thank you.", 1.0, 1.0, [], 10) == "not_japanese"
    assert filters.drop_reason("OKです", 1.0, 1.0, [], 10) is None


def test_no_voice():
    assert filters.drop_reason("ご視聴ありがとうございました", 3.0, 0.1, [], 10) == "no_voice"
    assert filters.drop_reason("ご視聴ありがとうございました", 3.0, 2.0, [], 10) is None


def test_too_fast():
    assert filters.drop_reason("あ" * 50, 2.0, 2.0, [], 10) == "too_fast"
    assert filters.drop_reason("あ" * 30, 2.0, 2.0, [], 10) is None
    assert filters.drop_reason("あ" * 15, 0.5, 0.5, [], 10) is None      # 不到 1 秒不算


def test_short_repeat():
    recent = [(5.0, "はい。")]
    assert filters.drop_reason("はい", 0.5, 0.3, recent, 8.0) == "repeat"
    assert filters.drop_reason("はい", 0.5, 0.5, recent, 8.0) is None     # 人声够长：10 秒里说两次「はい」是真话
    assert filters.drop_reason("はい", 0.5, 0.3, recent, 20.0) is None    # 超过 10 秒
    assert filters.drop_reason("そうですねえ本当に", 1.5, 1.5, [(5.0, "そうですねえ本当に")], 8.0) is None  # 长句不算
    older = [(1.0, "はい"), (2.0, "ええ"), (3.0, "うん")]
    assert filters.drop_reason("はい", 0.5, 0.5, older, 4.0) is None      # 只看前两条


def test_collapse_repeats():
    assert filters.collapse_repeats("ありがとうありがとうありがとうありがとうございます") == "ありがとうございます"
    assert filters.collapse_repeats("はいはいはい") == "はいはいはい"       # 3 次不动
    assert filters.collapse_repeats("今日はいい天気") == "今日はいい天気"


def test_looks_complete():
    assert filters.looks_complete("今日はいい天気ですね。")
    assert filters.looks_complete("お住まいはどちらですか？")
    assert filters.looks_complete("よろしくお願いします。")
    assert not filters.looks_complete("はい。")                        # 太短
    assert not filters.looks_complete("でも、あのお仕事が大変で")        # 没有句尾标点
    # 苹果自己补了句号，但话其实没说完
    assert not filters.looks_complete("オールブラックスの15連勝に終止符が。")   # 助词结尾
    assert not filters.looks_complete("東方のビザンチン文化の影響を強く。")      # 连用形
    assert not filters.looks_complete("主な調味料はピーナッツと砂糖。")          # 名词结尾
    assert not filters.looks_complete("ちょっとトリミアの社長にヘッドハンティングされて。")


def test_split_long():
    s = "今月のフレッシュマンは阿蘇市宮地にあります。鳥宮にお勤めの男性をご紹介します。よろしくお願いします。はい。"
    parts = filters.split_long(s, over=40)
    assert "".join(parts) == s
    assert len(parts) == 3 and all(len(p) >= 6 for p in parts)
    assert filters.split_long("短い文です。", over=40) == ["短い文です。"]
    nop = "あ" * 60
    assert filters.split_long(nop, over=40) == [nop]         # 没有标点就不拆


def test_one_char_question_is_kept():
    assert filters.drop_reason("何？", 0.5, 0.4, [], 10) is None
    assert filters.drop_reason("え?", 0.5, 0.4, [], 10) is None
    assert filters.drop_reason("あ。", 0.5, 0.4, [], 10) == "too_short"
    assert filters.drop_reason("何？", 0.5, 0.1, [], 10) == "no_voice"      # 没人声照样丢


def test_normalize_numbers():
    n = filters.normalize_numbers
    assert n("平成二十9年102月16日") == "平成29年12月16日"
    assert n("平成29年102月16日") == "平成29年12月16日"
    assert n("最終スコア二1対20") == "最終スコア21対20"
    assert n("二十6歳です") == "26歳です"
    assert n("十5人") == "15人"
    # 正常写法不碰
    for ok in ("平成29年12月16日", "10月2日", "二十歳", "2026年10月10日", "第二章", "102人", "十分です", "20対10"):
        assert n(ok) == ok


EN, KO = resolve("en"), resolve("ko")


def test_drop_reason_other_languages():
    drop = lambda s, lang, d=1.0, v=1.0: filters.drop_reason(s, d, v, [], 10, lang=lang)      # noqa: E731
    assert drop("Thank you.", EN) is None
    assert drop("25.", EN) is None                     # 「多少？」「25。」是真话
    assert drop("네.", KO) is None and drop("係。", resolve("yue")) is None
    assert drop("...", KO) == "too_short" and drop("a", EN) == "too_short"
    assert drop("Thank you.", EN, v=0.1) == "no_voice"
    assert drop("a" * 40, EN) is None and drop("a" * 60, EN) == "too_fast"


def test_split_long_other_languages():
    s = "Yes. I think so. The weather today is really nice, so we decided to walk to the park. Thank you."
    parts = filters.split_long(s, lang=EN)
    assert " ".join(parts) == s and len(parts) == 2      # 拆开再拼回去一个字不差，空格也在
    assert filters.split_long("Ask Dr. Smith.", lang=EN) == ["Ask Dr. Smith."]
    long = " ".join(["слово"] * 40)                       # 听写识别器不给标点：太长就从中间的空格切
    halves = filters.split_long(long, lang=resolve("ru"))
    assert len(halves) == 2 and " ".join(halves) == long
    short = " ".join(["word"] * 20)
    assert filters.split_long(short, lang=EN) == [short]


def test_looks_complete_other_languages():
    assert filters.looks_complete("It really works for most people.", lang=EN)
    assert not filters.looks_complete("I went to see Dr.", lang=EN)
    assert not filters.looks_complete("no punctuation at the end of this", lang=EN)


def test_numbers_are_never_collapsed_or_cut():
    for s in ("The limit is 100000000 dollars.", "123123123123", "1,000,000,000,000 dollars", "100000000美元"):
        assert filters.collapse_repeats(s) == s
    ru = ("По данным метеорологов завтра в столице ожидается что температура воздуха днём составит 36,6 градуса "
          "а ночью опустится до двадцати градусов и будет сильный ветер с дождём")
    parts = filters.split_long(ru, 40, lang=resolve("ru"))
    assert len(parts) == 2 and " ".join(parts) == ru and any("36,6" in p for p in parts)


def test_very_long_single_sentence_is_halved():
    s = "we need to talk about how much sleep people really get " * 4
    assert len(filters.split_long(s.strip() + ".", 40, lang=resolve("en"))) == 2
    assert len(filters.split_long("Teenagers need about 8.5 hours of sleep every night.", 40, lang=resolve("en"))) == 1


def test_one_character_answers():
    for text, code, want in (("5.", "en", None), ("Я.", "ru", None), ("٨؟", "ar", None), ("a.", "en", "too_short")):
        assert filters.drop_reason(text, 1.0, 1.0, [], 0.0, lang=resolve(code)) == want, text
