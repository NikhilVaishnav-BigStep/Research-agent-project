"""Reader node tests (T009) with a fake page reader; no network calls are made."""

import threading
from datetime import datetime, timezone

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Overwrite

from agents.research import reader as reader_module
from agents.research import stubs
from agents.research.graph import DEFAULT_NODES, build_research_graph
from agents.research.reader import MAX_CONTENT_CHARS, make_reader_node, sources_to_read, trim
from agents.research.search import make_search_node
from agents.research.state import (
    Outline,
    OutlineSection,
    SectionSources,
    checkpoint_serde,
    new_research_state,
)
from core.models import Source
from tools.fetch import FetchError, PageText
from tools.search import SearchResult

TOPIC = "EVs in India"
# Captured at import, before conftest replaces it with an offline stub.
REAL_READ_PAGE = reader_module._read_page


def src(n: int, content: str = "") -> Source:
    return Source(id=f"S{n}", url=f"https://site{n}.com/page", title=f"Page {n}", content=content)


def state_with(sources: list[Source], section_sources: dict[str, list[str]]):
    state = new_research_state(TOPIC)
    state.update(
        sources={s.id: s for s in sources},
        section_sources={sid: SectionSources(queries=["q"], source_ids=ids) for sid, ids in section_sources.items()},
    )
    return state


class FakeReader:
    """Maps URL -> text or exception (default: text naming the URL). Thread-safe call log."""

    def __init__(self, pages: dict[str, str | Exception] | None = None):
        self.pages = pages or {}
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, url: str) -> str:
        with self._lock:
            self.calls.append(url)
        out = self.pages.get(url, f"Text of {url}.")
        if isinstance(out, Exception):
            raise out
        return out


# ---------------------------------------------------------------- trim


def test_trim_keeps_short_text():
    assert trim("  short text \n") == "short text"


def test_trim_cuts_at_a_paragraph_or_sentence_boundary():
    text = "First paragraph here.\nSecond paragraph that is long enough to be cut off somewhere."
    assert trim(text, 40) == "First paragraph here."
    assert trim("One sentence. Two sentence. Three sentence", 30) == "One sentence. Two sentence."


def test_trim_hard_cuts_text_without_boundaries():
    assert trim("x" * 100, 10) == "x" * 10


# ---------------------------------------------------------------- which sources


def test_only_listed_sources_without_content_are_read_in_first_listed_order():
    state = state_with(
        [src(1), src(2, content="already read"), src(3), src(4)],
        {"market": ["S3", "S1", "S2"], "policy": ["S1", "S9"]},  # S4 unlisted, S9 unknown
    )
    assert sources_to_read(state) == ["S3", "S1"]


# ---------------------------------------------------------------- node


def test_reader_stores_text_on_each_source_under_the_same_id():
    fake = FakeReader()
    state = state_with([src(1), src(2)], {"market": ["S1", "S2"]})
    update = make_reader_node(fake)(state)

    assert list(update["sources"]) == ["S1", "S2"]
    for sid, source in update["sources"].items():
        assert source.id == sid
        assert source.content == f"Text of {source.url}."
        original = state["sources"][sid]
        assert (source.url, source.title, source.retrieved_at) == (original.url, original.title, original.retrieved_at)
    assert update["version"] == 1
    assert "errors" not in update
    assert sorted(fake.calls) == ["https://site1.com/page", "https://site2.com/page"]


def test_source_shared_by_two_sections_is_read_once():
    fake = FakeReader()
    make_reader_node(fake)(state_with([src(1)], {"market": ["S1"], "policy": ["S1"]}))
    assert fake.calls == ["https://site1.com/page"]


def test_content_is_trimmed():
    fake = FakeReader({"https://site1.com/page": "word " * 5000})
    update = make_reader_node(fake)(state_with([src(1)], {"market": ["S1"]}))
    assert len(update["sources"]["S1"].content) <= MAX_CONTENT_CHARS
    update = make_reader_node(fake, max_chars=50)(state_with([src(1)], {"market": ["S1"]}))
    assert len(update["sources"]["S1"].content) <= 50


def test_unreadable_pages_are_logged_and_others_still_read():
    fake = FakeReader(
        {
            "https://site1.com/page": FetchError("HTTPStatusError: 403 Forbidden"),
            "https://site3.com/page": "   ",
        }
    )
    update = make_reader_node(fake)(state_with([src(1), src(2), src(3)], {"market": ["S1", "S2", "S3"]}))
    assert list(update["sources"]) == ["S2"]
    assert [(e.node, e.message) for e in update["errors"]] == [
        ("reader", "[S1] HTTPStatusError: 403 Forbidden"),
        ("reader", "[S3] no readable text on the page"),
    ]


def test_nothing_to_read_returns_no_update():
    fake = FakeReader()
    assert make_reader_node(fake)(state_with([src(1, content="done")], {"market": ["S1"]})) == {}
    assert make_reader_node(fake)(new_research_state(TOPIC)) == {}
    assert fake.calls == []


def test_all_failures_return_errors_only():
    fake = FakeReader({"https://site1.com/page": FetchError("timeout")})
    update = make_reader_node(fake)(state_with([src(1)], {"market": ["S1"]}))
    assert set(update) == {"errors"}


def test_bugs_in_the_reader_propagate():
    def broken(url):
        raise KeyError("bug")

    with pytest.raises(KeyError):
        make_reader_node(broken)(state_with([src(1)], {"market": ["S1"]}))


def test_pages_are_read_in_parallel():
    barrier = threading.Barrier(3, timeout=5)

    def wait_for_others(url):
        barrier.wait()  # deadlocks (BrokenBarrierError) unless 3 reads run at once
        return "text"

    update = make_reader_node(wait_for_others, max_workers=3)(
        state_with([src(1), src(2), src(3)], {"market": ["S1", "S2", "S3"]})
    )
    assert len(update["sources"]) == 3


def test_invalid_node_arguments_are_rejected():
    with pytest.raises(ValueError):
        make_reader_node(FakeReader(), max_chars=0)
    with pytest.raises(ValueError):
        make_reader_node(FakeReader(), max_workers=0)


def test_default_node_uses_tools_fetch(monkeypatch):
    fetched_at = datetime(2026, 11, 20, tzinfo=timezone.utc)  # e.g. an older cached copy
    monkeypatch.setattr(reader_module, "_read_page", REAL_READ_PAGE)  # undo conftest's offline stub
    monkeypatch.setattr(  # ...but keep the network faked
        "tools.fetch.read_page_entry", lambda url: PageText(text=f"fetched {url}", fetched_at=fetched_at)
    )
    update = reader_module.reader(state_with([src(1)], {"market": ["S1"]}))
    assert update["sources"]["S1"].content == "fetched https://site1.com/page"
    assert update["sources"]["S1"].retrieved_at == fetched_at  # the real download date


def test_plain_str_read_fn_keeps_retrieved_at():
    state = state_with([src(1)], {"market": ["S1"]})
    before = state["sources"]["S1"].retrieved_at
    update = make_reader_node(read_fn=lambda url: "text")(state)
    assert update["sources"]["S1"].retrieved_at == before


def test_default_reader_is_offline_in_tests():
    update = reader_module.reader(state_with([src(1)], {"market": ["S1"]}))
    assert "network disabled" in update["errors"][0].message


# ---------------------------------------------------------------- graph


def test_graph_uses_real_reader_node_by_default():
    assert DEFAULT_NODES["reader"] is reader_module.reader


def planner_for(*sections: OutlineSection):
    out = Outline(topic=TOPIC, sections=list(sections))

    def planner(state):
        return {"outline": out, "sections": Overwrite(out.to_sections()), "section_sources": Overwrite({})}

    return planner


def fake_search(query, k):
    slug = query.split()[-1].lower()
    return [SearchResult(title=slug, url=f"https://{slug}.com/a", provider="fake")]


def test_graph_search_then_read_attaches_text_to_source_ids():
    graph = build_research_graph(
        {
            "planner": planner_for(OutlineSection(title="Market", subtopics=["sales"])),
            "search": make_search_node(fake_search),
            "reader": make_reader_node(FakeReader()),
            "writer": stubs.writer,  # the real writer needs an LLM
            "verify": stubs.verify,
        },
        checkpointer=InMemorySaver(serde=checkpoint_serde()),
    )
    config = {"configurable": {"thread_id": "t"}}
    result = graph.invoke(new_research_state(TOPIC), config)

    # One URL per query, so search adds a third ("... Market overview") to reach 3 sources (T008).
    assert result["section_sources"]["market"].source_ids == ["S1", "S2", "S3"]
    assert result["sources"]["S1"].content == "Text of https://market.com/a."
    assert result["sources"]["S2"].content == "Text of https://sales.com/a."
    assert result["sources"]["S3"].content == "Text of https://overview.com/a."
    assert result["errors"] == []
    saved = graph.get_state(config).values
    assert saved["sources"]["S2"].content == "Text of https://sales.com/a."


def test_rerun_only_retries_unread_sources():
    fake = FakeReader({"https://site2.com/page": FetchError("timeout")})
    node = make_reader_node(fake)
    state = state_with([src(1), src(2)], {"market": ["S1", "S2"]})
    state["sources"].update(node(state)["sources"])

    fake.pages = {}
    fake.calls.clear()
    second = node(state)
    assert fake.calls == ["https://site2.com/page"]
    assert list(second["sources"]) == ["S2"]


# ---------------------------------------------------------------- tracing (T043 review)


class RunRecorder(BaseCallbackHandler):
    """Records every chain run the graph's callbacks see, like LangSmith's tracer does."""

    def __init__(self):
        self.runs: dict = {}  # run_id -> (name, parent_run_id)

    def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None, **kwargs):
        self.runs[run_id] = (kwargs.get("name"), parent_run_id)

    def ancestors(self, run_id):
        names = []
        parent = self.runs[run_id][1]
        while parent in self.runs:
            names.append(self.runs[parent][0])
            parent = self.runs[parent][1]
        return names


def test_page_reads_stay_in_the_run_trace():
    """Page reads made in the reader's worker threads must stay inside the run's trace
    (callbacks / LangSmith), or T043's system metrics miss them as tool calls."""
    read = RunnableLambda(lambda url: f"Text of {url}.", name="FAKE_PAGE_READ")
    recorder = RunRecorder()
    graph = build_research_graph(
        {
            "planner": lambda s: {},
            "search": lambda s: {},
            "reader": make_reader_node(read.invoke),
            "writer": lambda s: {},
        }
    )
    graph.invoke(state_with([src(1), src(2)], {"market": ["S1", "S2"]}), {"callbacks": [recorder]})

    reads = [rid for rid, (name, _) in recorder.runs.items() if name == "FAKE_PAGE_READ"]
    assert len(reads) == 2  # one per source, both seen by the run's callbacks
    for rid in reads:
        assert "reader" in recorder.ancestors(rid)
