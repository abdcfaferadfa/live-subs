import pytest

from livesubs import lang
from livesubs.lang import JA, resolve, sentence_ends

EN, KO, TH = resolve("en"), resolve("ko"), resolve("th")


def cut(text, more=False):
    out, a = [], 0
    for b in sentence_ends(text, more):
        out.append(text[a:b].strip())
        a = b
    return out + ([text[a:].strip()] if text[a:].strip() else [])


def test_resolve():
    assert resolve("en") == resolve("英语") == resolve(" EN ") and EN.locale == "en-US"
    assert resolve("en-GB").locale == resolve("en_gb").locale == "en-GB" and resolve("en-GB").name == "英语"
    assert resolve("ja-JP") == JA
    assert resolve("no").locale == "nb-NO"
    assert resolve("es-419").locale == "es-419"
    for s in ("yue", "yue-CN", "zh-HK", "粤语"):
        assert resolve(s).code == "yue" and not resolve(s).spaced


@pytest.mark.parametrize("s", ["zh", "zh-CN", "zh_TW", "cmn", "中文"])
def test_resolve_rejects_chinese(s):
    with pytest.raises(ValueError, match="已经是中文"):
        resolve(s)


@pytest.mark.parametrize("s", ["", "xx", "klingon", "en-", "--list", "en-US; rm"])
def test_resolve_rejects_unknown(s):
    with pytest.raises(ValueError, match="不认识"):
        resolve(s)


def test_units():
    # 日语永远是字数，哪怕这一段全是英文（不然半句、收句的时机会变）
    assert JA.units("iPhone 17") == 9 and JA.units("今日は") == 3
    assert EN.units("a" * 22) == 10
    assert KO.units("안녕하세요") == 5


def test_join_adds_spaces_and_drops_junk():
    assert EN.join(["Good morning, everyone.", "Today I want"]) == "Good morning, everyone. Today I want"
    assert EN.join([",.... So what?", ". but it works."]) == "So what? but it works."
    assert EN.join(["  a   b ", "", "..."]) == "a b"
    assert JA.join(["今年で 5年目", "です。"]) == "今年で5年目です。"
    assert TH.join(["สวัสดี ครับ"]) == "สวัสดี ครับ"


@pytest.mark.parametrize("s", ["-5 degrees tonight.", ".5 percent growth.", "#1 song in Korea.", "¿Qué tal?",
                               "\"Yes,\" he said.", "$20."])
def test_clean_keeps_meaningful_heads(s):
    assert EN.join([s]) == s


@pytest.mark.parametrize("text, want", [
    ("I slept 8.5 hours. You?", ["I slept 8.5 hours.", "You?"]),
    ("Ask Dr. Smith. He knows.", ["Ask Dr. Smith.", "He knows."]),
    ("We start at 8 p.m. Eastern time.", ["We start at 8 p.m. Eastern time."]),
    ("Das findet am 3. Oktober statt. Gut.", ["Das findet am 3. Oktober statt.", "Gut."]),
    ("Вчера и т. д. Потом всё.", ["Вчера и т. д. Потом всё."]),
    ("Are you kidding?! No. I'm not.", ["Are you kidding?!", "No.", "I'm not."]),
    ("See No. 5 now.", ["See No. 5 now."]),
    ("\"Are you okay?\" he asked. Yes.", ["\"Are you okay?\" he asked.", "Yes."]),
    ("He said \"Go.\" Then left.", ["He said \"Go.\"", "Then left."]),
    ("Well... maybe. OK.", ["Well... maybe.", "OK."]),
    ("नमस्ते। आज मौसम अच्छा है।", ["नमस्ते।", "आज मौसम अच्छा है।"]),
    ("كيف حالك؟ أنا بخير.", ["كيف حالك؟", "أنا بخير."]),
    ("네. 알겠어요.", ["네.", "알겠어요."]),
    ("no punctuation here", ["no punctuation here"]),
])
def test_sentence_ends(text, want):
    assert cut(text) == want


def test_sentence_ends_waits_when_more_is_coming():
    assert sentence_ends("I slept 8.", more=True) == []       # 后面可能是 8.5
    assert sentence_ends("I slept 8.") == [10]
    assert sentence_ends("That was great.", more=True) == [15]
    assert EN.ends_sentence("According to Mr. Smith.") and not EN.ends_sentence("According to Dr.")


def test_plain():
    assert lang.plain("Hello, World!") == lang.plain("hello world")


def test_numbers_split_across_pieces():
    assert EN.join(["I paid 8", ".5 dollars."]) == "I paid 8.5 dollars."
    assert EN.join(["...5 people came."]) == "5 people came."
    assert EN.join([".5 percent"]) == ".5 percent"
    assert not EN.ends_sentence("You owe 123.", more=True)          # 后面可能是 .45
    assert EN.ends_sentence("You owe 123.") and EN.ends_sentence("It is done.", more=True)


def test_more_abbreviations():
    for s in ("Sen. Warren spoke.", "El presidente de EE. UU. habló.", "Es kostet ca. 50 Euro.", "It was Jan. 6 last year.",
              "د. أحمد هنا.", "วันนี้ ดร. สมชาย มา"):
        assert len(cut(s)) == 1, s
    assert cut("I said no. 네. 네.") == ["I said no.", "네.", "네."]


def test_common_wrong_codes():
    assert resolve("jp").is_ja and resolve("kr").code == "ko"


def test_separate_numbers_are_not_merged():
    from livesubs import filters
    assert EN.join(["We have 10.", "5 are broken."]) == "We have 10. 5 are broken."
    assert EN.join(["In 2020,", "45 people came."]) == "In 2020, 45 people came."
    s = "We invited 100. 25 came. The rest of the guests told us they could not make it because of the rain."
    assert " ".join(filters.split_long(s, 40, lang=EN)) == s
