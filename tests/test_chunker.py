"""kb/chunker.py: report sections -> chunks with section and source metadata. Offline."""

import pytest
from langchain_core.documents import Document

from core.models import Claim, Report, Section, SectionStatus, Source
from kb.chunker import DEFAULT_MAX_CHARS, Chunk, chunk_report, chunk_section, split_sentences


def src(n: int) -> Source:
    return Source(id=f"S{n}", url=f"https://example{n}.com/page", title=f"Source {n}")


SOURCES = {s.id: s for s in (src(1), src(2), src(3))}


def section(title: str, *claims: tuple[str, list[str]]) -> Section:
    return Section(
        title=title,
        claims=[Claim(text=text, source_ids=ids) for text, ids in claims],
        status=SectionStatus.VERIFIED,
    )


def report(*sections: Section) -> Report:
    return Report(topic="EV two-wheelers in India", sections=list(sections), sources=dict(SOURCES))


def body(chunk: Chunk) -> str:
    return chunk.text.split("\n\n", 1)[1]


# ------------------------------------------------------------------ metadata


def test_small_section_is_one_chunk_with_its_metadata():
    rep = report(
        section("Market size", ("Sales grew 40% in 2025 [S1].", ["S1"]), ("Prices fell [S2].", ["S2"]))
    )

    [chunk] = chunk_report(rep)

    assert chunk.id == "market-size#0"
    assert (chunk.section_id, chunk.section_title, chunk.chunk_index) == ("market-size", "Market size", 0)
    assert chunk.source_ids == ["S1", "S2"]
    assert chunk.source_urls == ["https://example1.com/page", "https://example2.com/page"]
    assert chunk.text == "Market size\n\nSales grew 40% in 2025 [S1].\n\nPrices fell [S2]."


def test_each_chunk_lists_only_the_sources_its_claims_cite():
    claim = "x" * 70
    rep = report(section("Policy", (claim + " [S1].", ["S1"]), (claim + " [S2].", ["S2"]), (claim + " [S3].", ["S3", "S1"])))

    chunks = chunk_report(rep, max_chars=100)

    assert [c.source_ids for c in chunks] == [["S1"], ["S2"], ["S3", "S1"]]
    assert [c.source_urls[0] for c in chunks] == [
        "https://example1.com/page",
        "https://example2.com/page",
        "https://example3.com/page",
    ]


def test_chunks_never_cross_sections_and_keep_report_order():
    rep = report(
        section("Intro", ("A [S1].", ["S1"])),
        section("Empty"),  # no claims: no chunks
        section("Outlook", ("B [S2].", ["S2"]), ("C [S3].", ["S3"])),
    )

    chunks = chunk_report(rep)

    assert [(c.id, c.section_title) for c in chunks] == [("intro#0", "Intro"), ("outlook#0", "Outlook")]
    assert body(chunks[1]) == "B [S2].\n\nC [S3]."


# ------------------------------------------------------------------ sizes


def test_claims_are_packed_whole_up_to_max_chars():
    claims = [(f"Claim {i} " + "word " * 15 + f"[S{i % 3 + 1}].", [f"S{i % 3 + 1}"]) for i in range(12)]
    rep = report(section("Findings", *claims))

    chunks = chunk_report(rep, max_chars=300)

    assert len(chunks) > 1
    assert all(len(body(c)) <= 300 for c in chunks)
    # Every claim appears whole, exactly once, in order.
    paragraphs = [p for c in chunks for p in body(c).split("\n\n")]
    assert paragraphs == [text for text, _ in claims]
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))


def test_long_claim_is_split_at_sentences_and_every_piece_keeps_its_sources():
    sentences = [f"Sentence {i} says something about scooters and batteries." for i in range(10)]
    long_claim = " ".join(sentences) + " [S2]"
    rep = report(section("Batteries", (long_claim, ["S2", "S3"])))

    chunks = chunk_report(rep, max_chars=150)

    assert len(chunks) >= 4
    assert all(len(body(c)) <= 150 for c in chunks)
    assert all(c.source_ids == ["S2", "S3"] for c in chunks)
    assert " ".join(body(c) for c in chunks) == long_claim  # nothing lost or reordered
    assert all(body(c)[0] == "S" for c in chunks)  # cuts fall at sentence starts


def test_sentence_without_breaks_is_word_wrapped():
    giant = " ".join(["electric"] * 100) + " [S1]"  # one 'sentence' of ~900 chars
    chunks = chunk_report(report(section("Raw", (giant, ["S1"]))), max_chars=120)

    assert all(len(body(c)) <= 120 for c in chunks)
    assert " ".join(body(c) for c in chunks) == giant


def test_default_size_keeps_a_typical_section_in_few_chunks():
    claims = [("A paragraph of about two hundred characters. " * 4 + "[S1].", ["S1"]) for _ in range(8)]
    chunks = chunk_report(report(section("Typical", *claims)))
    assert all(len(body(c)) <= DEFAULT_MAX_CHARS for c in chunks)
    # 185-char claims: 6 fit in 1200 (6 x 185 + 5 separators = 1120), the other 2 follow.
    assert [body(c).count("\n\n") + 1 for c in chunks] == [6, 2]


@pytest.mark.parametrize("bad", [0, 99])
def test_tiny_max_chars_rejected(bad):
    with pytest.raises(ValueError, match="max_chars"):
        chunk_report(report(section("X", ("A [S1].", ["S1"]))), max_chars=bad)


# ------------------------------------------------------------------ integrity


def test_unknown_source_is_an_error_not_an_invented_url():
    sec = section("Orphan", ("A [S9].", ["S9"]))
    with pytest.raises(ValueError, match="unknown source ids: \\['S9'\\]"):
        chunk_section(sec, SOURCES)


def test_ids_are_stable_and_editing_one_section_leaves_the_others_alone():
    rep = report(section("Intro", ("A [S1].", ["S1"])), section("Outlook", ("B [S2].", ["S2"])))
    before = chunk_report(rep)
    assert chunk_report(rep) == before  # deterministic

    rep.replace_section(section("Outlook", ("B changed [S3].", ["S3"])))
    after = chunk_report(rep)

    assert after[0] == before[0]
    assert after[1].id == before[1].id == "outlook#0"
    assert after[1].source_ids == ["S3"]
    assert chunk_section(rep.get_section("outlook"), rep.sources) == [after[1]]


# ------------------------------------------------------------------ documents


def test_document_round_trip_with_flat_metadata():
    [chunk] = chunk_report(report(section("Market size", ("A [S1, S2].", ["S1", "S2"]))))

    doc = chunk.to_document()

    assert isinstance(doc, Document)
    assert doc.id == "market-size#0" and doc.page_content == chunk.text
    assert all(isinstance(v, (str, int)) for v in doc.metadata.values())  # any vector store
    assert doc.metadata["section_title"] == "Market size"
    assert Chunk.from_document(doc) == chunk


# ------------------------------------------------------------------ sentences


@pytest.mark.parametrize(
    "text, expected",
    [
        ("A grew. B fell.", ["A grew.", "B fell."]),
        ("A grew 40%. [S1] B fell [S2]. C!", ["A grew 40%. [S1]", "B fell [S2].", "C!"]),
        ("A grew. [S1, S3]\nB fell?", ["A grew. [S1, S3]", "B fell?"]),
        ("No end mark [S1]", ["No end mark [S1]"]),
        ("Version 2.5 is out.", ["Version 2.5 is out."]),
    ],
)
def test_split_sentences(text, expected):
    assert split_sentences(text) == expected
