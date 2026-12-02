"""Source-sentiment node (T028): per-source sentiment from a local Hugging Face model.

For every source the report cites (`Report.references()`), the node splits its page
text (`Source.content`, filled by the reader) into passages (`split_passages`: whole
paragraphs, packed up to MAX_PASSAGE_CHARS; longer paragraphs split at sentence
boundaries; at most MAX_PASSAGES per source), classifies each passage with the model
from `HF_SENTIMENT_MODEL` (default `cardiffnlp/twitter-roberta-base-sentiment-latest`,
negative / neutral / positive), and aggregates per source: `scores` = mean of the
passage probabilities, `label` = the most likely label of that mean, `passage_labels`
= how many passages got each label. Results go to `source_sentiments[source_id]`.

The model runs locally on the CPU (no key, no quota). It is downloaded from the
Hugging Face Hub on first use (~500 MB), loaded once per process, and only when there
is something to classify. Inputs longer than the model's 512 tokens are truncated by
the pipeline, but passages are kept well below that. Set `SOURCE_SENTIMENT_ENABLED=false`
to skip the node entirely (no download, no results).

Limitation: the default model was trained on tweets. On factual article text it
leans towards `neutral`, so a source labelled neutral often means "factual", not
"balanced"; the mean `scores` show how close the other labels came.

Re-runs (same pattern as T027's sentiment node): a source whose result is still valid
(`SourceSentiment.text_hash` == `source_hash(source, settings_key(model, max_passages))`,
i.e. same page text, same model, same passage cap) is not classified again; results
for sources the report no longer cites, or whose text or model changed, are deleted
(`None` through `merge_by_id`) or replaced.

Failures:

* A cited source without page text (the reader could not read it) is logged to
  `errors` as `[<source id>] ...` and skipped.
* A classifier failure for one source (including a `KeyError`/`IndexError` from the
  model library) is logged and that source is skipped; if it fails for every source
  it should classify, the first error is raised.
* The model failing to load (e.g. no network for the first download) is raised.
* Programming errors (`AttributeError`, `TypeError`, `NameError`, `AssertionError`,
  `ImportError`) always propagate.
"""

import logging
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache
from typing import Any

from agents.analysis.state import (
    AnalysisState,
    SentimentLabel,
    SentimentScores,
    SourceSentiment,
    source_hash,
)
from agents.research.state import ErrorRecord
from core.config import get_settings
from core.models import Source

logger = logging.getLogger(__name__)

NODE_NAME = "source_sentiment"
MAX_PASSAGE_CHARS = 1000  # ~250 tokens: well inside the model's 512-token window
MAX_PASSAGES = 20  # per source; the reader keeps at most 6000 characters anyway
BATCH_SIZE = 16
LABELS: tuple[SentimentLabel, ...] = ("negative", "neutral", "positive")
# Model label names -> our labels. cardiffnlp's "latest" models name them; older
# checkpoints only have LABEL_0..2 in the same order.
_LABEL_ALIASES: dict[str, SentimentLabel] = {
    "negative": "negative", "neg": "negative", "label_0": "negative",
    "neutral": "neutral", "neu": "neutral", "label_1": "neutral",
    "positive": "positive", "pos": "positive", "label_2": "positive",
}
# Exceptions that mean a bug in our code, never a failed model call. Unlike the LLM
# nodes, LookupError is not here: KeyError/IndexError raised inside the model library
# are a failed classification of that source, logged and skipped (review on PR #33).
_BUG_TYPES = (AttributeError, TypeError, NameError, AssertionError, ImportError)

# A classifier takes passages and returns, per passage, the probability of each label.
Classifier = Callable[[list[str]], list[SentimentScores]]


class SourceSentimentError(Exception):
    """The classifier returned something unusable for a source."""


# ------------------------------------------------------------------------------ passages


def _pieces(paragraph: str, max_chars: int) -> list[str]:
    """Split one paragraph into pieces of at most `max_chars`: at sentence ends, then words."""
    if len(paragraph) <= max_chars:
        return [paragraph]
    pieces: list[str] = []
    current = ""
    for sentence in re.split(r"(?<=[.!?])\s+", paragraph):
        while len(sentence) > max_chars:  # one very long sentence: cut at a space (or hard)
            cut = sentence.rfind(" ", 0, max_chars)
            cut = cut if cut >= max_chars // 2 else max_chars
            if current:
                pieces.append(current)
                current = ""
            pieces.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if current and len(current) + 1 + len(sentence) > max_chars:
            pieces.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        pieces.append(current)
    return [p for p in pieces if p]


def split_passages(text: str, max_chars: int = MAX_PASSAGE_CHARS, max_passages: int = MAX_PASSAGES) -> list[str]:
    """Page text -> passages of whole paragraphs, each at most `max_chars`, at most `max_passages`."""
    if max_chars < 1 or max_passages < 1:
        raise ValueError("max_chars and max_passages must be at least 1")
    paragraphs = [" ".join(p.split()) for p in text.splitlines()]
    passages: list[str] = []
    current = ""
    for paragraph in (p for p in paragraphs if p):
        for piece in _pieces(paragraph, max_chars):
            if current and len(current) + 1 + len(piece) > max_chars:
                passages.append(current)
                current = piece
            else:
                current = f"{current} {piece}".strip()
    if current:
        passages.append(current)
    return passages[:max_passages]


# ------------------------------------------------------------------------------ model


def to_scores(raw: Sequence[Mapping[str, Any]]) -> SentimentScores:
    """One passage's pipeline output (`[{"label", "score"}, ...]`) as SentimentScores.

    Raises:
        SourceSentimentError: A label the model uses is not negative/neutral/positive.
    """
    scores = dict.fromkeys(LABELS, 0.0)
    for item in raw:
        label = _LABEL_ALIASES.get(str(item["label"]).strip().lower())
        if label is None:
            raise SourceSentimentError(
                f"model label {item['label']!r} is not negative/neutral/positive; "
                "HF_SENTIMENT_MODEL must be a 3-class sentiment model"
            )
        scores[label] = float(item["score"])
    return SentimentScores(**scores)


_load_lock = threading.Lock()


@lru_cache(maxsize=2)
def _cached_pipeline(model_name: str) -> Any:
    from transformers import pipeline  # lazy: torch and transformers are slow to import

    logger.info("Loading sentiment model %s", model_name)
    # top_k=None: every label's probability; truncation guards the 512-token window.
    return pipeline("text-classification", model=model_name, top_k=None, truncation=True)


def _load_classifier(model_name: str) -> Classifier:
    """The Hugging Face classifier for `model_name`, loaded once per process. Tests replace it."""
    with _load_lock:  # parallel first calls must not load the model twice
        pipe = _cached_pipeline(model_name)

    def classify(passages: list[str]) -> list[SentimentScores]:
        outputs = pipe(passages, batch_size=BATCH_SIZE)
        return [to_scores(out) for out in outputs]

    return classify


# ------------------------------------------------------------------------------ aggregate


def settings_key(model_name: str, max_passages: int) -> str:
    """What besides the page text decides a source's result; part of its `text_hash`."""
    return f"model={model_name}|max_passages={max_passages}"


def aggregate(
    source_id: str, passage_scores: Sequence[SentimentScores], text_hash: str = "", model: str = ""
) -> SourceSentiment:
    """Per-source result: mean probabilities, their most likely label, and per-passage label counts."""
    if not passage_scores:
        raise SourceSentimentError("no passage scores to aggregate")
    n = len(passage_scores)
    mean = SentimentScores(
        **{label: round(sum(getattr(s, label) for s in passage_scores) / n, 4) for label in LABELS}
    )
    counts = {label: 0 for label in LABELS}
    for s in passage_scores:
        counts[s.label()] += 1
    return SourceSentiment(
        source_id=source_id,
        label=mean.label(),
        scores=mean,
        passages=n,
        passage_labels=counts,
        model=model,
        text_hash=text_hash,
    )


def analyse_source(
    classifier: Classifier, source: Source, *, model: str = "", max_passages: int = MAX_PASSAGES
) -> SourceSentiment:
    """Sentiment of one source's page text with `model` (recorded on the result and in its
    hash). Raises SourceSentimentError or the classifier's errors."""
    passages = split_passages(source.content, max_passages=max_passages)
    if not passages:
        raise SourceSentimentError("no page text to analyse")
    scores = classifier(passages)
    if len(scores) != len(passages):
        raise SourceSentimentError(f"classifier returned {len(scores)} results for {len(passages)} passages")
    return aggregate(source.id, scores, source_hash(source, settings_key(model, max_passages)), model)


# ------------------------------------------------------------------------------ node


def make_source_sentiment_node(
    classifier: Classifier | None = None,
    *,
    model: str | None = None,
    max_passages: int = MAX_PASSAGES,
):
    """Source-sentiment node using `classifier` (default: the pipeline for `model`, or
    `HF_SENTIMENT_MODEL`, loaded only when a source needs classifying). `model` also names
    the results (and their hash) when a custom `classifier` is given.

    With `SOURCE_SENTIMENT_ENABLED=false` the node does nothing (no model load)."""
    if max_passages < 1:
        raise ValueError("max_passages must be at least 1")

    def source_sentiment(state: AnalysisState) -> dict[str, Any]:
        settings = get_settings()
        if not settings.source_sentiment_enabled:
            return {}
        model_name = model or settings.hf_sentiment_model
        key = settings_key(model_name, max_passages)
        report = state["report"]
        known = dict(state.get("source_sentiments") or {})
        cited = report.references()
        # Still valid: same page text, model and passage cap as when they were classified.
        current = {
            s.id: known[s.id] for s in cited if s.id in known and known[s.id].text_hash == source_hash(s, key)
        }
        todo = [s for s in cited if s.id not in current]
        stale = [sid for sid in known if sid not in current]  # changed or no longer cited

        errors: list[ErrorRecord] = []

        def log(source_id: str, message: str) -> None:
            errors.append(ErrorRecord(node=NODE_NAME, message=f"[{source_id}] {message}"))

        readable = []
        for source in todo:
            if source.content.strip():
                readable.append(source)
            else:
                log(source.id, "no page text to analyse (the page could not be read); source skipped")

        new: dict[str, SourceSentiment] = {}
        if readable:
            run = classifier or _load_classifier(model_name)
            failures: list[tuple[Source, Exception]] = []
            for source in readable:
                try:
                    new[source.id] = analyse_source(run, source, model=model_name, max_passages=max_passages)
                except _BUG_TYPES:
                    raise  # a bug in our code, not a failed classification
                except Exception as exc:
                    logger.warning("Source sentiment failed for %s", source.id, exc_info=True)
                    failures.append((source, exc))
            if failures and len(failures) == len(readable):
                raise failures[0][1]  # nothing could be classified: fail loudly
            for source, exc in failures:
                log(source.id, f"classification failed ({type(exc).__name__}: {exc}); source skipped")

        update: dict[str, Any] = {}
        # None deletes stale entries (merge_by_id); re-classified ones replace them.
        changes: dict[str, SourceSentiment | None] = {**dict.fromkeys(stale), **new}
        if changes:
            update["source_sentiments"] = changes
        if errors:
            update["errors"] = errors
        return update

    return source_sentiment


source_sentiment = make_source_sentiment_node()
