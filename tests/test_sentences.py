from livesubs.sentences import SentenceBuilder, clean_ja
from livesubs.lang import resolve


def make(**kw):
    ids = iter(range(1, 1000))
    return SentenceBuilder(lambda: next(ids), **kw)


def closes(actions):
    return [a[1] for a in actions if a[0] == "close"]


def shows(actions):
    return [a[2] for a in actions if a[0] == "show"]


def test_clean_ja_removes_spaces():
    assert clean_ja("お住まいはどちらですか ？えーと") == "お住まいはどちらですか？えーと"
    assert clean_ja("今年で 5年目") == "今年で5年目"
    assert clean_ja("hello world") == "hello world"


def test_complete_sentence_closes_after_grace():
    b = make()
    b.on_speech_start(1.0)
    assert shows(b.on_partial("今日はいい", 1.0, True)) == ["今日はいい"]
    b.on_flush_sent(1, 3.4, "pause", 3.0, wall=100.0)
    assert shows(b.on_final("今日はいい天気ですね。そうですね。", 1.0, 3.0)) == ["今日はいい天気ですね。そうですね。"]
    b.on_flushed(1, wall=100.2)
    assert closes(b.tick(3.5, 100.25)) == []           # 还在 120 毫秒的等待里
    c = closes(b.tick(3.6, 100.33))
    assert len(c) == 1 and c[0].text == "今日はいい天気ですね。そうですね。"
    assert c[0].t0 == 1.0 and c[0].t1 == 3.0 and not c[0].from_partial
    assert b.idle()


def test_late_final_after_flushed_is_included():
    b = make()
    b.on_speech_start(0.0)
    b.on_partial("こんにちは", 0.0, True)
    b.on_flush_sent(1, 2.0, "pause", 1.6, wall=10.0)
    b.on_flushed(1, wall=10.2)
    b.on_final("こんにちは、今日はよろしくお願いします。", 0.0, 1.6)    # 迟到的定稿
    c = closes(b.tick(2.2, 10.33))
    assert c[0].text == "こんにちは、今日はよろしくお願いします。"


def test_only_partial_waits_one_second_then_uses_it():
    b = make()
    b.on_speech_start(0.0)
    b.on_partial("こんにちは、今日はよろしくお願いします。", 0.0, True)
    b.on_flush_sent(1, 2.0, "pause", 1.6, wall=10.0)
    b.on_flushed(1, wall=10.2)
    assert closes(b.tick(2.2, 10.5)) == []
    c = closes(b.tick(3.0, 11.25))
    assert len(c) == 1 and c[0].from_partial
    assert c[0].text == "こんにちは、今日はよろしくお願いします。"


def test_incomplete_piece_merges_when_speech_resumes():
    b = make()
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 1.4, "pause", 1.0, wall=10.0)
    b.on_final("でも、あのお仕事。", 0.0, 1.0)            # 苹果自己补了句号
    b.on_flushed(1, wall=10.1)
    assert closes(b.tick(1.5, 10.3)) == []              # 不像完整句子：先不收
    b.on_speech_start(1.6)                               # 0.6 秒后又开口（< 0.8）
    assert closes(b.tick(1.9, 10.6)) == []
    b.on_flush_sent(2, 4.4, "pause", 4.0, wall=13.0)
    b.on_final("疲れてもうどれぐらい経つんですか？", 1.6, 4.0)
    b.on_flushed(2, wall=13.1)
    c = closes(b.tick(4.5, 13.3))
    assert len(c) == 1
    assert c[0].text == "でも、あのお仕事疲れてもうどれぐらい経つんですか？"
    assert c[0].t0 == 0.0 and c[0].t1 == 4.0


def test_incomplete_piece_closes_alone_when_nobody_speaks():
    b = make()
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 1.4, "pause", 1.0, wall=10.0)
    b.on_final("やっぱりその", 0.0, 1.0)
    b.on_flushed(1, wall=10.1)
    assert closes(b.tick(1.6, 10.3)) == []
    assert closes(b.tick(1.85, 10.5)) == []              # 1.0 + 0.8 + 0.1 还没到
    c = closes(b.tick(1.95, 10.6))
    assert len(c) == 1 and c[0].text == "やっぱりその"


def test_merge_disabled_when_gap_equals_pause():
    b = make(pause_ms=400, merge_gap_ms=400)
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 1.4, "pause", 1.0, wall=10.0)
    b.on_final("やっぱりその", 0.0, 1.0)
    b.on_flushed(1, wall=10.1)
    assert len(closes(b.tick(1.5, 10.3))) == 1


def test_force_flush_always_closes():
    b = make()
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 12.5, "force", 12.5, wall=10.0)
    b.on_final("長い長い話の途中で", 0.0, 12.5)
    b.on_flushed(1, wall=10.1)
    c = closes(b.tick(12.6, 10.3))
    assert len(c) == 1 and c[0].reason == "force"


def test_merge_stops_at_length_cap():
    b = make(max_chars=20)
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 3.4, "pause", 3.0, wall=10.0)
    b.on_final("これはとても長い文章で二十文字を超えています", 0.0, 3.0)   # 没有句尾标点，但超过上限
    b.on_flushed(1, wall=10.1)
    assert len(closes(b.tick(3.5, 10.3))) == 1


def test_unsolicited_final_closes_complete_sentence():
    b = make()
    b.on_speech_start(0.0)
    acts = b.on_final("今月のフレッシュマンをご紹介します。", 0.0, 5.0)
    c = closes(acts)
    assert len(c) == 1 and c[0].reason == "auto" and c[0].t1 == 5.0
    # 不完整的主动定稿：留着接后面
    b.on_speech_start(5.5)
    assert closes(b.on_final("えーと", 5.5, 6.0)) == []
    assert shows(b.on_partial("今は", 6.0, True)) == ["えーと今は"]


def test_partial_without_speech_is_ignored():
    b = make()
    assert b.on_partial("あ。", 3.0, speech_recent=False) == []
    assert b.idle()


def test_short_noise_with_no_text_produces_nothing():
    b = make()
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 0.6, "short", 0.2, wall=10.0)
    b.on_flushed(1, wall=10.1)
    assert b.tick(0.7, 10.3) == []
    assert b.idle()


def test_shown_then_empty_is_dropped():
    b = make()
    b.on_speech_start(0.0)
    b.on_partial("あ", 0.0, True)
    b.on_partial("", 0.0, True)
    b.on_flush_sent(1, 0.6, "short", 0.2, wall=10.0)
    b.on_flushed(1, wall=10.1)
    acts = b.tick(0.7, 10.3)
    assert acts == [("drop", 1)]


def test_flush_timeout_reports_and_salvages_partial():
    b = make()
    b.on_speech_start(0.0)
    b.on_partial("こんにちは皆さん", 0.0, True)
    b.on_flush_sent(1, 2.0, "pause", 1.6, wall=10.0)
    assert b.tick(2.5, 12.9) == []
    acts = b.tick(2.6, 13.1)
    assert ("asr_timeout",) in acts
    c = closes(acts)
    assert c[0].text == "こんにちは皆さん" and c[0].from_partial
    assert b.idle()


def test_voiced_is_measured_between_closes():
    b = make()
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 3.4, "pause", 3.0, wall=10.0)
    b.on_final("今日はいい天気ですね。そうですね。", 0.0, 3.0)
    b.on_flushed(1, wall=10.0)
    c = closes(b.tick(3.5, 10.2, voiced_total=2.5))
    assert abs(c[0].voiced - 2.5) < 1e-6
    b.on_speech_start(5.0)
    b.on_flush_sent(2, 7.4, "pause", 7.0, wall=20.0)
    b.on_final("明日も晴れるといいですね。", 5.0, 7.0)
    b.on_flushed(2, wall=20.0)
    c = closes(b.tick(7.5, 20.2, voiced_total=4.0))
    assert abs(c[0].voiced - 1.5) < 1e-6


def test_abort_keeps_partial_tail_after_finals():
    b = make()
    b.on_speech_start(0.0)
    b.on_final("えーと", 0.0, 1.0)                  # 苹果主动定稿了前半句
    b.on_partial("今日はいい天気ですね", 1.0, True)
    c = closes(b.abort("asr_restart"))
    assert c[0].text == "えーと今日はいい天気ですね"


def test_stray_final_without_flush_is_closed_not_left_hanging():
    # 没有定稿指令在等时苹果自己吐了个短字（纯音乐、没判成人声）：以前会一直挂到下一句、再粘在它前面
    b = make()
    assert b.tick(5.0, 100.0) == []
    b.on_final("あ。", 5.0, 5.3)
    assert closes(b.tick(5.5, 100.5)) == []                  # 先等 1 秒看有没有后续
    c = closes(b.tick(6.2, 101.1))
    assert len(c) == 1 and c[0].text == "あ。" and c[0].reason == "auto"
    assert b.idle()
    b.on_speech_start(120.0)
    b.on_flush_sent(1, 122.0, "pause", 121.6, wall=200.0)
    b.on_final("今日はいい天気ですね。", 120.0, 121.6)
    b.on_flushed(1, wall=200.1)
    c = closes(b.tick(122.1, 200.3))
    assert c[0].text == "今日はいい天気ですね。" and c[0].t0 == 120.0


def test_stray_final_waits_while_someone_is_speaking():
    b = make()
    b.tick(5.0, 100.0)
    b.on_speech_start(4.0)
    b.on_final("そうなんですよ", 4.0, 5.0)                    # 苹果自己中途定稿了一段，人还在说
    assert closes(b.tick(8.0, 103.0, speaking=True)) == []
    assert not b.idle()


def test_stale_partial_only_is_withdrawn():
    # 只有临时字、没有定稿指令会来收：撤掉（不当成一句收——定稿字之后来了会重复）
    b = make()
    b.tick(1.0, 100.0)
    b.on_partial("もしもし", 1.0, True)
    assert b.tick(1.5, 100.5) == []
    out = b.tick(2.5, 101.2)
    assert closes(out) == [] and [a[0] for a in out] == ["drop"] and b.idle()


def test_partial_of_next_sentence_is_not_committed_twice():
    # 上一句没出字；下一句的临时字已经在显示，这时下一句的定稿字到了：只能出一条
    b = make(merge_gap_ms=400)
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 2.4, "pause", 2.0, wall=100.0)
    b.on_speech_start(2.5)
    b.on_partial("そうですね本当に", 2.5, True)
    b.on_flush_sent(2, 4.4, "pause", 4.0, wall=101.0)
    out = b.on_final("そうですね、本当にそう思います。", 2.5, 4.0)
    b.on_flushed(2, wall=101.1)
    out += b.tick(4.6, 101.3)
    cl = closes(out)
    assert [c.text for c in cl] == ["そうですね、本当にそう思います。"] and b.idle()
    assert cl[0].t0 == 2.5 and cl[0].t1 == 4.0               # 时间是它自己的，没被上一句的边界带歪


def test_abort_uses_pending_speech_end_for_late_built_sentence():
    seen = []
    b = make(voiced_fn=lambda a, z: seen.append((a, z)) or 2.0)
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 2.4, "pause", 2.0, wall=100.0)
    b.on_partial("今日はいい天気ですね", 0.0, True)          # 这句是发完定稿指令之后才建起来的
    c = closes(b.abort("asr_timeout"))
    assert c[0].t1 == 2.0 and seen[-1][1] > 2.0


def test_two_flushes_close_together_stay_two_sentences():
    # 前一个定稿回执还在 120 毫秒的等待里，后一个就到了：以前前一个的分句边界被直接丢掉
    b = make(merge_gap_ms=400)
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 2.4, "pause", 2.0, wall=100.0)
    b.on_speech_start(2.5)
    b.on_flush_sent(2, 4.4, "pause", 4.0, wall=101.0)
    b.on_final("今日はいい天気ですね。", 0.0, 2.0)
    b.on_flushed(1, wall=101.30)
    assert closes(b.tick(4.5, 101.35)) == []
    out = closes(b.on_final("そうですね、本当に。", 2.5, 4.0))   # 起点在第一条定稿点之后：是下一句的
    assert [c.text for c in out] == ["今日はいい天気ですね。"]
    b.on_flushed(2, wall=101.40)
    out = closes(b.tick(4.6, 101.6))
    assert [c.text for c in out] == ["そうですね、本当に。"] and b.idle()


def test_later_flushed_marks_earlier_ones_and_tick_closes_them_in_order():
    b = make(merge_gap_ms=400)
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 2.4, "pause", 2.0, wall=100.0)
    b.on_final("今日はいい天気ですね。", 0.0, 2.0)
    b.on_flush_sent(2, 4.4, "pause", 4.0, wall=101.0)
    b.on_flushed(2, wall=101.4)                               # 1 的回执丢了，只来了 2 的
    out = closes(b.tick(4.6, 101.6))
    assert [c.text for c in out] == ["今日はいい天気ですね。"] and b.idle()


def test_tail_partial_is_kept_when_its_final_never_comes():
    # 前半句有定稿、后半句只有临时字，定稿回执到了后半句的定稿却没来：后半句不能丢
    b = make()
    b.on_speech_start(0.0)
    b.on_final("昨日は", 0.0, 0.8)
    b.on_partial("東京に行きました。", 0.8, True)
    b.on_flush_sent(1, 2.4, "pause", 2.0, wall=100.0)
    b.on_flushed(1, wall=100.1)
    assert closes(b.tick(2.5, 100.3)) == []                  # 多等一会儿
    c = closes(b.tick(3.3, 101.2))
    assert len(c) == 1 and c[0].text == "昨日は東京に行きました。" and not c[0].from_partial


def test_partial_of_the_next_sentence_does_not_delay_or_join_this_one():
    b = make()
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 2.4, "pause", 2.0, wall=100.0)
    b.on_final("今日はいい天気ですね。そうですね。", 0.0, 2.0)
    b.on_speech_start(2.6)
    b.on_partial("ところで", 2.6, True)                       # 下一句已经开口了
    b.on_flushed(1, wall=100.1)
    c = closes(b.tick(3.0, 100.25))
    assert len(c) == 1 and c[0].text == "今日はいい天気ですね。そうですね。"


def test_voiced_comes_from_the_sentence_own_time_range():
    spans = {}

    def voiced(t0, t1):
        spans["last"] = (t0, t1)
        return 3.0 if t0 < 1 else 0.5

    b = make(voiced_fn=voiced, merge_gap_ms=400)
    b.on_speech_start(0.0)
    b.on_flush_sent(1, 3.4, "pause", 3.0, wall=100.0)
    b.on_final("今日はいい天気ですね。そうですね。", 0.0, 3.0)
    b.on_speech_start(3.5)
    b.on_flush_sent(2, 4.4, "pause", 4.0, wall=100.5)
    b.on_flushed(1, wall=101.0)
    a = closes(b.tick(4.5, 101.2, voiced_total=3.5))          # A 收句时 B 已经说完：B 的人声不能算到 A 头上
    assert a[0].voiced == 3.0
    b.on_final("はい。", 3.5, 4.0)
    b.on_flushed(2, wall=101.3)
    c = closes(b.tick(4.6, 101.5, voiced_total=3.5))
    assert c[0].text == "はい。" and c[0].voiced == 0.5 and spans["last"][0] < 3.5 < 4.0 < spans["last"][1]


def test_english_pieces_are_joined_with_spaces():
    b = make(lang=resolve("en"))
    b.on_speech_start(0.0)
    show = b.on_final("Good morning.", 0.0, 1.0)
    show = b.on_partial("today I want", 1.2, True)
    assert show[-1][2] == "Good morning. today I want"
    out = b.on_final(". Today I want to talk about sleep.", 1.2, 4.0)      # 够长、有句尾标点：当场收句
    closed = [a[1] for a in out if a[0] == "close"]
    assert closed and closed[0].text == "Good morning. Today I want to talk about sleep."


def test_english_abbreviation_does_not_close():
    b = make(lang=resolve("en"))
    out = b.on_final("According to what we heard from Dr.", 0.0, 2.0)
    assert not [a for a in out if a[0] == "close"]
