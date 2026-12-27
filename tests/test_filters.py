from livesubs import filters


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
