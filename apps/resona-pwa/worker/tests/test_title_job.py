import pytest

from resona_project_worker.title_job import (
    TITLE_EXCERPT_SEPARATOR,
    excerpt_for_title,
    title_from_result,
)


def test_short_text_goes_whole():
    assert excerpt_for_title("  Kontrolle Knie rechts.  ", 100) == "Kontrolle Knie rechts."


def test_long_text_goes_as_start_middle_and_end():
    words = [f"w{i:04d}" for i in range(2000)]
    text = " ".join(words)
    excerpt = excerpt_for_title(text, 1000)
    assert len(excerpt) <= 1000
    head, middle, tail = excerpt.split(TITLE_EXCERPT_SEPARATOR)
    assert head.startswith("w0000")
    assert tail.endswith("w1999")
    assert "w1000" in middle or "w0999" in middle
    # Cut at word boundaries: every excerpt holds whole words only.
    for part in (head, middle, tail):
        assert all(token in words for token in part.split())


def test_long_text_without_spaces_is_cut_hard():
    excerpt = excerpt_for_title("x" * 5000, 1000)
    assert len(excerpt) <= 1000
    assert excerpt.count(TITLE_EXCERPT_SEPARATOR) == 2


@pytest.mark.parametrize(("structured", "title"), [
    ({"title": {"title": "  „Befund Knie rechts.“ "}}, "Befund Knie rechts"),
    ({"title": "Arztbrief Entlassung"}, "Arztbrief Entlassung"),
    ({"title": {"title": ""}}, None),
    ({"title": {"title": "x" * 81}}, None),
    ({"title": {"_raw": "kaputt"}}, None),
    (None, None),
])
def test_title_from_result(structured, title):
    assert title_from_result({"structured": structured}) == title
