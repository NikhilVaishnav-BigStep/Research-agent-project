from core.citations import find_citations, marker_pattern, rewrite_citations, strip_citations


def test_find_citations_in_first_appearance_order():
    text = "Sales grew [S3, S1]. Prices fell [S2]. Again [S1]."
    assert find_citations(text) == ["S3", "S1", "S2"]


def test_find_citations_matches_given_ids_of_any_format():
    assert find_citations("A [doc-7] and [S1].", {"doc-7"}) == ["doc-7", "S1"]
    assert find_citations("A [doc-7].") == []  # not a known or generic id: plain text


def test_find_citations_tolerates_spacing_and_src_ids():
    assert find_citations("A [ S1 ,S2 ] B [src_1a2b3c].") == ["S1", "S2", "src_1a2b3c"]


def test_brackets_that_are_not_markers_are_ignored():
    assert find_citations("See [note] and [1] and [S1 extra].") == []


def test_rewrite_keeps_and_drops_ids():
    text = "Sales grew [S1, S3]. Prices fell [S9]."
    out = rewrite_citations(text, lambda ids: [i for i in ids if i != "S9" and i != "S3"])
    assert out == "Sales grew [S1]. Prices fell."


def test_rewrite_deduplicates_ids_within_a_marker():
    assert rewrite_citations("A [S1, S1, S2].", lambda ids: ids) == "A [S1, S2]."


def test_strip_citations():
    assert strip_citations("A [S1] b [S2, S3], c [S4].") == "A b, c."


def test_marker_pattern_prefers_longest_given_id():
    pattern = marker_pattern({"S1", "S1x"})
    assert pattern.fullmatch("[S1x]").group(1) == "S1x"
