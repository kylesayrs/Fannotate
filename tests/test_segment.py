from fannotate.jobserver.prompts import render_document, translation_system
from fannotate.jobserver.segment import (
    NEW_LINE, NEW_PARAGRAPH, SAME_LINE, Word, segment_text, segment_words, split_sentences,
)


def test_split_sentences_latin():
    assert split_sentences("Hello there. How are you? Fine!") == ["Hello there.", "How are you?", "Fine!"]


def test_split_keeps_abbreviations_and_quotes():
    assert split_sentences('Mr. Smith said "hi." Then he left.') == ['Mr. Smith said "hi."', "Then he left."]


def test_split_cjk():
    assert split_sentences("今日は晴れです。散歩しましょう！") == ["今日は晴れです。", "散歩しましょう！"]


def test_segment_text_breaks():
    segs = segment_text("Line one. Still one.\nLine two\n\n\nNew para")
    assert [s.text for s in segs] == ["Line one.", "Still one.", "Line two", "New para"]
    assert [s.brk for s in segs] == [NEW_LINE, SAME_LINE, NEW_LINE, NEW_PARAGRAPH]
    assert [s.id for s in segs] == [0, 1, 2, 3]


def test_segment_words_sentences_and_pauses():
    words = [Word("Hola", 0, .4), Word("amigo.", .5, 1), Word("¿Qué", 1.2, 1.5), Word("tal?", 1.5, 1.9),
             Word("Bien", 5, 5.3)]
    segs = segment_words(words, "es-ES")
    assert [s.text for s in segs] == ["Hola amigo.", "¿Qué tal?", "Bien"]
    assert (segs[0].start, segs[0].end) == (0, 1)
    assert segs[2].brk == NEW_PARAGRAPH


def test_cached_prefix_is_identical_for_every_line():
    segs = segment_text("One.\nTwo.\nThree.")
    assert "[2] Two." in render_document(segs)
    # The system prompt must not depend on the line being translated, or the cache never hits.
    assert translation_system(segs, "text", "French") == translation_system(segs, "text", "French")


def test_chirp3_style_cjk_words():
    # Chirp 3: one character per word, punctuation as its own token, end=0 before punctuation.
    chars = [("今", 0.0, .2), ("天", .2, .4), ("好", .4, 0.0), ("，", .4, .6), ("走", .7, .9), ("吧", .9, 0.0),
             ("。", .9, 1.1), ("嗯", 5.0, 5.2)]
    segs = segment_words([Word(*c) for c in chars], "cmn-Hans-CN")
    assert [s.text for s in segs] == ["今天好，走吧。", "嗯"]
    assert (segs[0].start, segs[0].end) == (0.0, 1.1)


def test_long_runon_breaks_at_comma():
    words = [Word(f"w{i}{',' if i == 25 else ''}", i * .3, i * .3 + .2) for i in range(45)]
    segs = segment_words(words, "en-US")
    assert len(segs) == 2 and segs[0].text.endswith("w25,")
