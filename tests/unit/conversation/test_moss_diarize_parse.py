"""MOSS moss-diarize inline labels: [start][Sxx] text[end]."""

from __future__ import annotations

from reachy_subconscious_expression_app.conversation import moss_diarize as md


PROBE_TEXT = (
    "[0.06][S01] Hello ...[4.02][4.91][S02] And I am ...[8.88]"
)


def test_parse_probe_two_speaker_clip():
    segs = md.parse_moss_diarize_text(PROBE_TEXT)
    assert [(s.speaker_id, s.text, s.start_s, s.end_s) for s in segs] == [
        (1, "Hello ...", 0.06, 4.02),
        (2, "And I am ...", 4.91, 8.88),
    ]


def test_parse_single_speaker_with_end():
    segs = md.parse_moss_diarize_text("[0.07][S01] Hello there.[1.44]")
    assert len(segs) == 1
    assert segs[0].speaker_id == 1
    assert segs[0].text == "Hello there."
    assert segs[0].start_s == 0.07
    assert segs[0].end_s == 1.44


def test_parse_missing_end_keeps_text():
    segs = md.parse_moss_diarize_text("[1.00][S02] still talking")
    assert len(segs) == 1
    assert segs[0].speaker_id == 2
    assert segs[0].text == "still talking"
    assert segs[0].start_s == 1.00
    assert segs[0].end_s is None


def test_parse_empty_and_plain_text():
    assert md.parse_moss_diarize_text("") == []
    assert md.parse_moss_diarize_text(None) == []
    plain = md.parse_moss_diarize_text("just words")
    assert len(plain) == 1
    assert plain[0].speaker_id is None
    assert plain[0].text == "just words"


def test_labeled_for_llm_uses_speaker_n_prefix():
    segs = md.parse_moss_diarize_text(PROBE_TEXT)
    labeled = md.labeled_for_llm(segs)
    assert labeled.startswith("Speaker 1:")
    assert "Speaker 2:" in labeled
    assert "[S01]" not in labeled
    assert "[0.06]" not in labeled


def test_has_speaker_labels():
    assert md.has_speaker_labels(PROBE_TEXT) is True
    assert md.has_speaker_labels("hello") is False
    assert md.has_speaker_labels("[0.07] no speaker") is False
