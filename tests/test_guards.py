from livesubs.translate import guards

JA = "今日はいい天気ですね。"


def test_ok():
    assert guards.check(JA, "今天天气真好啊。") == guards.OK


def test_empty_output():
    assert guards.check(JA, "") == guards.RETRY
    assert guards.check(JA, "  ", retried=True) == guards.EMPTY
    assert guards.check(JA, "", style="generic") == guards.EMPTY      # 通用模型说是乱码：不重翻


def test_newline_and_leak():
    assert guards.check(JA, "今天天气真好。\n解释：这是一句问候") == guards.RETRY
    assert guards.check(JA, "【背景信息】今天天气真好") == guards.RETRY
    assert guards.check(JA, "参考以下术语表") == guards.RETRY
    # 重翻后还是多行：只取第一行，第一行干净就用
    assert guards.check(JA, "今天天气真好。\n多余的一行", retried=True) == guards.OK
    assert guards.check(JA, "【待翻译文本】\n今日は", retried=True) == guards.EMPTY


def test_leftover_kana():
    assert guards.check(JA, "今天はいい天气") == guards.RETRY
    assert guards.check(JA, "今天はいい天气", retried=True) == guards.EMPTY
    assert guards.check("ラーメンを食べた", "吃了拉面ー") == guards.OK   # 长音符不算假名


def test_too_long():
    assert guards.check("はい。", "是" * 40) == guards.RETRY
    assert guards.check("はい。", "是" * 40, retried=True) == guards.EMPTY
    assert guards.check("はい。", "好的，没问题。") == guards.OK          # 短句给了最少 12 字的余量


def test_first_line():
    assert guards.first_line("\n  “你好”\n第二行") == "你好"
    assert guards.first_line("") == ""


def test_leak_needs_the_bracketed_heading():
    assert guards.check("背景を説明します。", "我来说明一下背景信息。") == guards.OK      # 正常译文里的四个字
    assert guards.check(JA, "【背景信息】今天天气真好", retried=True) == guards.EMPTY


def test_stream_ok_and_clean_zh():
    assert guards.stream_ok(JA, "今天天气")
    assert not guards.stream_ok(JA, "今天は")                       # 夹了假名：先不上屏
    assert not guards.stream_ok(JA, "【背景信息】今天")
    assert not guards.stream_ok("はい。", "好" * 20)                 # 长度失控
    assert guards.clean_zh("哈哈哈哈哈哈哈哈哈哈哈哈") == "哈哈"
    assert guards.clean_zh("今天天气真好。") == "今天天气真好。"
