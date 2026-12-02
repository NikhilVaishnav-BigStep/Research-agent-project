"""Per-source sentiment (T028): passages, label mapping, aggregation, the node and the graph. Offline."""

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from agents.analysis import source_sentiment as node_module
from agents.analysis import stubs
from agents.analysis.graph import build_analysis_graph
from agents.analysis.source_sentiment import (
    MAX_PASSAGE_CHARS,
    SourceSentimentError,
    aggregate,
    MAX_PASSAGES,
    make_source_sentiment_node,
    settings_key,
    split_passages,
    to_scores,
)
from agents.analysis.state import (
    SentimentScores,
    SourceSentiment,
    checkpoint_serde,
    new_analysis_state,
    source_hash,
)
from core.config import get_settings
from core.models import Claim, Report, Section, SectionStatus, Source

# The LLM-backed analysis nodes (T027 sentiment, T029 recommendations) run as stubs here;
# source sentiment uses the real node (with conftest's offline model, or a FakeClassifier).
NO_LLM = {"sentiment": stubs.sentiment, "recommendations": stubs.recommendations}

DEFAULT_MODEL = "cardiffnlp/twitter-roberta-base-sentiment-latest"

# Captured at import, before conftest replaces it with an offline fake.
REAL_LOAD_CLASSIFIER = node_module._load_classifier

POS = SentimentScores(negative=0.05, neutral=0.15, positive=0.8)
NEU = SentimentScores(negative=0.1, neutral=0.8, positive=0.1)
NEG = SentimentScores(negative=0.7, neutral=0.2, positive=0.1)


def src(sid: str, content: str = "Sales grew strongly.") -> Source:
    return Source(id=sid, url=f"https://{sid.lower()}.example/a", title=sid, content=content)


def make_report(*sources: Source, uncited: tuple[Source, ...] = ()) -> Report:
    claims = [Claim(text=f"Fact [{s.id}].", source_ids=[s.id]) for s in sources]
    section = Section(title="Market", claims=claims, status=SectionStatus.VERIFIED)
    return Report(topic="EVs", sections=[section], sources={s.id: s for s in (*sources, *uncited)})


def state_for(report: Report) -> dict:
    """The state a node sees for a fresh analysis (the graph unwraps new_analysis_state's Overwrites)."""
    return {**new_analysis_state(report), "section_sentiments": {}, "source_sentiments": {}, "errors": []}


class FakeClassifier:
    """Scores per passage by keyword ("good" -> POS, "bad" -> NEG, else NEU); records calls."""

    def __init__(self, fail_on: str | None = None):
        self.calls: list[list[str]] = []
        self.fail_on = fail_on

    def __call__(self, passages):
        self.calls.append(list(passages))
        if self.fail_on and any(self.fail_on in p for p in passages):
            raise RuntimeError("model crashed")
        return [POS if "good" in p else NEG if "bad" in p else NEU for p in passages]


# ------------------------------------------------------------------------------ passages


def test_short_paragraphs_are_packed_into_one_passage():
    assert split_passages("First line.\n\nSecond   line.\nThird.") == ["First line. Second line. Third."]


def test_passages_respect_the_size_limit():
    paragraphs = "\n".join(f"Paragraph {i} " + "word " * 40 for i in range(10))
    passages = split_passages(paragraphs, max_chars=300)
    assert len(passages) > 1 and all(len(p) <= 300 for p in passages)
    assert " ".join(passages) == " ".join(" ".join(paragraphs.split("\n")).split())  # nothing lost


def test_long_paragraph_is_split_at_sentences_then_words():
    sentence = "This sentence is about electric scooters. "
    passages = split_passages(sentence * 50, max_chars=200)
    assert all(len(p) <= 200 for p in passages)
    assert all(p.endswith(".") for p in passages[:-1])  # cut at sentence ends
    no_stops = "word " * 300
    assert all(len(p) <= 200 for p in split_passages(no_stops, max_chars=200))


def test_passages_are_capped_and_blank_text_gives_none():
    text = "\n".join("x" * 900 for _ in range(30))
    assert len(split_passages(text, max_passages=5)) == 5
    assert split_passages("  \n\n \n") == []
    with pytest.raises(ValueError):
        split_passages("text", max_chars=0)


def test_default_passages_fit_the_model_window():
    assert MAX_PASSAGE_CHARS <= 1500  # ~4 characters per token, model window is 512 tokens


# ------------------------------------------------------------------------------ labels


def test_cardiffnlp_labels_map_to_scores():
    raw = [{"label": "positive", "score": 0.7}, {"label": "neutral", "score": 0.2}, {"label": "negative", "score": 0.1}]
    assert to_scores(raw) == SentimentScores(negative=0.1, neutral=0.2, positive=0.7)


def test_numbered_labels_of_older_checkpoints_map_too():
    raw = [{"label": "LABEL_0", "score": 0.6}, {"label": "LABEL_1", "score": 0.3}, {"label": "LABEL_2", "score": 0.1}]
    assert to_scores(raw).label() == "negative"


def test_a_model_with_other_labels_is_rejected():
    with pytest.raises(SourceSentimentError, match="3-class sentiment model"):
        to_scores([{"label": "joy", "score": 0.9}])


def test_label_ties_go_to_neutral():
    assert SentimentScores(negative=0.4, neutral=0.4, positive=0.2).label() == "neutral"


# ------------------------------------------------------------------------------ aggregate


def test_aggregate_averages_passages_per_source():
    result = aggregate("S1", [POS, POS, NEG], text_hash="h")
    assert result.source_id == "S1" and result.passages == 3 and result.text_hash == "h"
    assert result.scores.positive == pytest.approx((0.8 + 0.8 + 0.1) / 3, abs=1e-4)
    assert result.label == "positive"
    assert result.passage_labels == {"negative": 1, "neutral": 0, "positive": 2}


def test_aggregate_uses_mean_probabilities_not_a_vote():
    # Two weakly positive passages vs one strongly negative one: the mean is negative.
    weak_pos = SentimentScores(negative=0.3, neutral=0.3, positive=0.4)
    strong_neg = SentimentScores(negative=0.98, neutral=0.01, positive=0.01)
    result = aggregate("S1", [weak_pos, weak_pos, strong_neg])
    assert result.passage_labels["positive"] == 2 and result.label == "negative"


def test_aggregate_needs_passages():
    with pytest.raises(SourceSentimentError):
        aggregate("S1", [])


# ------------------------------------------------------------------------------ node


def test_node_classifies_each_cited_source():
    report = make_report(src("S1", "A good year.\nAnother good month."), src("S2", "A bad outlook."))
    classifier = FakeClassifier()
    update = make_source_sentiment_node(classifier)(state_for(report))
    results = update["source_sentiments"]
    assert {sid: r.label for sid, r in results.items()} == {"S1": "positive", "S2": "negative"}
    assert results["S1"].model == DEFAULT_MODEL
    assert results["S1"].text_hash == source_hash(report.sources["S1"], settings_key(DEFAULT_MODEL, MAX_PASSAGES))
    assert "errors" not in update


def test_uncited_sources_are_not_classified():
    report = make_report(src("S1"), uncited=(src("S9", "good"),))
    classifier = FakeClassifier()
    update = make_source_sentiment_node(classifier)(state_for(report))
    assert set(update["source_sentiments"]) == {"S1"}
    assert classifier.calls == [["Sales grew strongly."]]


def test_source_without_page_text_is_logged_and_skipped():
    report = make_report(src("S1"), src("S2", content=""))
    update = make_source_sentiment_node(FakeClassifier())(state_for(report))
    assert set(update["source_sentiments"]) == {"S1"}
    (error,) = update["errors"]
    assert error.node == "source_sentiment" and error.message.startswith("[S2] no page text")


def test_no_readable_source_does_not_load_the_model(monkeypatch):
    def must_not_load(model_name):
        raise AssertionError("model loaded with nothing to classify")

    monkeypatch.setattr(node_module, "_load_classifier", must_not_load)
    update = node_module.source_sentiment(state_for(make_report(src("S1", content=""))))
    assert "source_sentiments" not in update and update["errors"]


def test_one_failing_source_is_logged_others_kept():
    report = make_report(src("S1", "good news"), src("S2", "this one breaks"))
    update = make_source_sentiment_node(FakeClassifier(fail_on="breaks"))(state_for(report))
    assert set(update["source_sentiments"]) == {"S1"}
    assert "[S2] classification failed (RuntimeError: model crashed)" in update["errors"][0].message


def test_every_source_failing_raises():
    report = make_report(src("S1", "breaks"), src("S2", "breaks too"))
    with pytest.raises(RuntimeError, match="model crashed"):
        make_source_sentiment_node(FakeClassifier(fail_on="breaks"))(state_for(report))


def test_wrong_number_of_results_is_a_failure():
    report = make_report(src("S1"), src("S2", "fine"))

    def short(passages):
        return [] if passages == ["fine"] else [NEU] * len(passages)

    update = make_source_sentiment_node(short)(state_for(report))
    assert "returned 0 results for 1 passages" in update["errors"][0].message


def test_bugs_propagate():
    def broken(passages):
        raise TypeError("bug")

    with pytest.raises(TypeError):
        make_source_sentiment_node(broken)(state_for(make_report(src("S1"))))


@pytest.mark.parametrize("error", [KeyError("logits"), IndexError("list index out of range")])
def test_lookup_errors_from_the_model_library_are_logged_per_source(error):
    """Review on PR #33: KeyError/IndexError raised by the model library are a failed
    classification of that source, not a bug that fails the whole run."""

    def flaky(passages):
        if passages == ["breaks"]:
            raise error
        return [POS for _ in passages]

    update = make_source_sentiment_node(flaky)(state_for(make_report(src("S1", "good"), src("S2", "breaks"))))
    assert set(update["source_sentiments"]) == {"S1"}
    assert f"[S2] classification failed ({type(error).__name__}" in update["errors"][0].message


def test_switching_the_model_reclassifies_every_source():
    """Review on PR #33: results from another model are not reused."""
    s1, s2 = src("S1", "good"), src("S2", "bad")
    first = make_source_sentiment_node(FakeClassifier(), model="old/model")(state_for(make_report(s1, s2)))
    assert {r.model for r in first["source_sentiments"].values()} == {"old/model"}

    classifier = FakeClassifier()
    state = {**state_for(make_report(s1, s2)), "source_sentiments": first["source_sentiments"]}
    update = make_source_sentiment_node(classifier, model="new/model")(state)
    assert classifier.calls == [["good"], ["bad"]]  # both classified again
    assert {r.model for r in update["source_sentiments"].values()} == {"new/model"}

    # Same model again: nothing to do.
    state = {**state, "source_sentiments": update["source_sentiments"]}
    assert make_source_sentiment_node(FakeClassifier(), model="new/model")(state) == {}


def test_hf_sentiment_model_setting_change_reclassifies(monkeypatch):
    s1 = src("S1", "good")
    node = make_source_sentiment_node(FakeClassifier())
    first = node(state_for(make_report(s1)))["source_sentiments"]
    monkeypatch.setenv("HF_SENTIMENT_MODEL", "other/sentiment-model")
    get_settings.cache_clear()
    update = node({**state_for(make_report(s1)), "source_sentiments": first})
    assert update["source_sentiments"]["S1"].model == "other/sentiment-model"


def test_changing_the_passage_cap_reclassifies():
    s1 = src("S1", "good")
    first = make_source_sentiment_node(FakeClassifier(), max_passages=20)(state_for(make_report(s1)))
    state = {**state_for(make_report(s1)), "source_sentiments": first["source_sentiments"]}
    assert "S1" in make_source_sentiment_node(FakeClassifier(), max_passages=5)(state)["source_sentiments"]


def test_disabled_node_does_nothing(monkeypatch):
    def must_not_load(model_name):
        raise AssertionError("model loaded although the node is disabled")

    monkeypatch.setattr(node_module, "_load_classifier", must_not_load)
    monkeypatch.setenv("SOURCE_SENTIMENT_ENABLED", "false")
    get_settings.cache_clear()
    assert node_module.source_sentiment(state_for(make_report(src("S1", "good")))) == {}


def test_rerun_skips_unchanged_reclassifies_changed_and_drops_uncited():
    s1, s2 = src("S1", "good"), src("S2", "bad")
    node = make_source_sentiment_node(classifier := FakeClassifier())
    state = state_for(make_report(s1, s2))
    first = node(state)["source_sentiments"]

    # Same thread later: S1 unchanged, S2's text changed, S3 newly cited, old S9 no longer cited.
    s2_new = src("S2", "good now")
    old_s9 = first["S1"].model_copy(update={"source_id": "S9"})
    state = {**state_for(make_report(s1, s2_new, src("S3", "bad"))), "source_sentiments": {**first, "S9": old_s9}}
    classifier.calls.clear()
    update = node(state)["source_sentiments"]
    assert classifier.calls == [["good now"], ["bad"]]  # S1 not classified again
    assert update["S2"].label == "positive" and update["S3"].label == "negative"
    assert update["S9"] is None  # deleted through merge_by_id
    assert "S1" not in update  # kept as is


def test_nothing_to_do_returns_no_update():
    s1 = src("S1", "good")
    node = make_source_sentiment_node(FakeClassifier())
    state = state_for(make_report(s1))
    done = node(state)["source_sentiments"]
    assert node({**state, "source_sentiments": done}) == {}


def test_default_loader_uses_the_configured_model(monkeypatch):
    """Without a classifier the node builds the HF pipeline for HF_SENTIMENT_MODEL (here faked)."""
    monkeypatch.setattr(node_module, "_load_classifier", REAL_LOAD_CLASSIFIER)  # undo conftest's fake loader...
    seen = []

    def fake_pipeline(model_name):
        seen.append(model_name)
        # Shape of transformers' text-classification pipeline output with top_k=None.
        return lambda passages, batch_size: [
            [{"label": "positive", "score": 0.9}, {"label": "neutral", "score": 0.08}, {"label": "negative", "score": 0.02}]
            for _ in passages
        ]

    monkeypatch.setattr(node_module, "_cached_pipeline", fake_pipeline)  # ...but keep the model faked
    monkeypatch.setenv("HF_SENTIMENT_MODEL", "my/sentiment-model")
    update = make_source_sentiment_node()(state_for(make_report(src("S1"))))
    assert seen == ["my/sentiment-model"]
    assert update["source_sentiments"]["S1"].label == "positive"


def test_default_model_is_cardiffnlp(monkeypatch):
    from core.config import Settings

    assert Settings().hf_sentiment_model == "cardiffnlp/twitter-roberta-base-sentiment-latest"


def test_invalid_node_arguments_are_rejected():
    with pytest.raises(ValueError):
        make_source_sentiment_node(FakeClassifier(), max_passages=0)


# ------------------------------------------------------------------------------ graph


def test_graph_runs_source_sentiment_between_sentiment_and_recommendations():
    report = make_report(src("S1", "good"), src("S2", "bad"))
    graph = build_analysis_graph({**NO_LLM, "source_sentiment": make_source_sentiment_node(FakeClassifier())})
    result = graph.invoke(new_analysis_state(report))
    assert {sid: r.label for sid, r in result["source_sentiments"].items()} == {"S1": "positive", "S2": "negative"}
    assert result["overall_sentiment"] is not None  # T027's results are untouched


def test_default_graph_is_offline_in_tests():
    """conftest replaces the model loader, so the default node never downloads anything."""
    result = build_analysis_graph(NO_LLM).invoke(new_analysis_state(make_report(src("S1"))))
    assert result["source_sentiments"]["S1"].label == "neutral"


def test_stub_marks_readable_cited_sources_neutral():
    update = stubs.source_sentiment(new_analysis_state(make_report(src("S1"), src("S2", content=""))))
    assert {sid: r.label for sid, r in update["source_sentiments"].items()} == {"S1": "neutral"}


def test_results_survive_checkpointing():
    graph = build_analysis_graph(
        {**NO_LLM, "source_sentiment": make_source_sentiment_node(FakeClassifier())},
        checkpointer=InMemorySaver(serde=checkpoint_serde()),
    )
    config = {"configurable": {"thread_id": "t"}}
    graph.invoke(new_analysis_state(make_report(src("S1", "good"))), config)
    saved = graph.get_state(config).values["source_sentiments"]["S1"]
    assert isinstance(saved, SourceSentiment) and isinstance(saved.scores, SentimentScores)
    assert saved.label == "positive"
