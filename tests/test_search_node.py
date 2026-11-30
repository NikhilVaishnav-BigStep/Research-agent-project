"""Search node tests (T008) with a fake search function; no network calls are made."""

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Overwrite

from agents.research import search as search_module
from agents.research import stubs
from agents.research.graph import DEFAULT_NODES, build_research_graph
from agents.research.search import (
    MAX_QUERY_CHARS,
    QUERIES_PER_SECTION,
    build_queries,
    make_search_node,
)
from agents.research.state import (
    Outline,
    OutlineSection,
    SectionSources,
    checkpoint_serde,
    new_research_state,
)
from core.config import ConfigError
from core.models import Claim, Report, Section, Source
from tools.search import SearchError, SearchResult

TOPIC = "EVs in India"
# Captured at import, before conftest replaces it with an offline stub.
REAL_WEB_SEARCH = search_module._web_search


def hit(url: str, title: str = "") -> SearchResult:
    return SearchResult(title=title or url, url=url, snippet=f"about {url}", provider="fake")


class FakeSearch:
    """Returns scripted results per query (default: none) and records every call."""

    def __init__(self, results: dict[str, list[SearchResult] | Exception] | None = None):
        self.results = results or {}
        self.calls: list[tuple[str, int]] = []

    def __call__(self, query: str, k: int) -> list[SearchResult]:
        self.calls.append((query, k))
        out = self.results.get(query, [])
        if isinstance(out, Exception):
            raise out
        return out[:k]


def outline(*sections: OutlineSection) -> Outline:
    return Outline(topic=TOPIC, sections=list(sections))


MARKET = OutlineSection(title="Market", subtopics=["2025 sales volume", "top manufacturers"])
POLICY = OutlineSection(title="Policy", subtopics=["FAME II subsidy"])


def state_with(out: Outline, **extra):
    state = new_research_state(TOPIC)
    state.update(outline=out, sections=out.to_sections(), **extra)
    return state


# ---------------------------------------------------------------- queries


def test_two_queries_per_section_title_then_subtopic():
    assert QUERIES_PER_SECTION == 2
    assert build_queries(TOPIC, MARKET) == ["EVs in India Market", "EVs in India 2025 sales volume"]


def test_query_does_not_repeat_topic_already_in_subtopic():
    section = OutlineSection(title="Outlook", subtopics=["EVs in India by 2030"])
    assert build_queries(TOPIC, section) == ["EVs in India Outlook", "EVs in India by 2030"]


def test_duplicate_and_blank_candidates_are_skipped():
    section = OutlineSection(title="Market", subtopics=["  ", "market", "Prices  in\n2025"])
    assert build_queries(TOPIC, section) == ["EVs in India Market", "EVs in India Prices in 2025"]


def test_section_without_subtopics_gets_one_query():
    assert build_queries(TOPIC, OutlineSection(title="Overview")) == ["EVs in India Overview"]


def test_long_queries_are_truncated_at_a_word_boundary():
    section = OutlineSection(title="Market", subtopics=["word " * 200])
    query = build_queries(TOPIC, section)[1]
    assert len(query) <= MAX_QUERY_CHARS
    assert query.endswith("word")


# ---------------------------------------------------------------- source IDs


def test_sources_get_sequential_ids_in_first_seen_order():
    fake = FakeSearch(
        {
            "EVs in India Market": [hit("https://a.com"), hit("https://b.com")],
            "EVs in India 2025 sales volume": [hit("https://c.com")],
            "EVs in India Policy": [hit("https://d.com")],
        }
    )
    update = make_search_node(fake)(state_with(outline(MARKET, POLICY)))

    assert list(update["sources"]) == ["S1", "S2", "S3", "S4"]
    assert [str(s.url) for s in update["sources"].values()] == [
        "https://a.com/", "https://b.com/", "https://c.com/", "https://d.com/",
    ]
    assert all(s.id == sid for sid, s in update["sources"].items())
    assert update["section_sources"] == {
        "market": SectionSources(
            queries=["EVs in India Market", "EVs in India 2025 sales volume"], source_ids=["S1", "S2", "S3"]
        ),
        "policy": SectionSources(
            queries=["EVs in India Policy", "EVs in India FAME II subsidy"], source_ids=["S4"]
        ),
    }
    assert update["version"] == 1
    assert len(fake.calls) == 4 and all(k == search_module.RESULTS_PER_QUERY for _, k in fake.calls)


def test_duplicate_urls_share_one_id():
    fake = FakeSearch(
        {
            "EVs in India Market": [hit("https://a.com/page"), hit("https://A.com/page/#top")],
            "EVs in India 2025 sales volume": [hit("https://a.com/page/"), hit("https://b.com")],
        }
    )
    update = make_search_node(fake)(state_with(outline(MARKET)))
    assert list(update["sources"]) == ["S1", "S2"]
    assert update["section_sources"]["market"].source_ids == ["S1", "S2"]


def test_same_url_in_two_sections_is_one_source_listed_under_both():
    fake = FakeSearch(
        {"EVs in India Market": [hit("https://shared.com")], "EVs in India Policy": [hit("https://shared.com")]}
    )
    update = make_search_node(fake)(state_with(outline(MARKET, POLICY)))
    assert list(update["sources"]) == ["S1"]
    assert update["section_sources"]["market"].source_ids == ["S1"]
    assert update["section_sources"]["policy"].source_ids == ["S1"]


def test_ids_are_stable_across_runs():
    """Known URLs keep their ID; new URLs continue after the highest S<n>."""
    existing = {
        "S1": Source(id="S1", url="https://a.com", title="A"),
        "S7": Source(id="S7", url="https://b.com", title="B"),
        "src_legacy": Source(url="https://legacy.com", title="L"),
    }
    fake = FakeSearch({"EVs in India Policy": [hit("https://b.com/"), hit("https://new.com"), hit("https://legacy.com")]})
    update = make_search_node(fake)(state_with(outline(POLICY), sources=existing))

    assert list(update["sources"]) == ["S8"]  # only the new URL is returned
    assert update["section_sources"]["policy"].source_ids == ["S7", "S8", "src_legacy"]


def test_sources_can_be_cited_in_a_report():
    fake = FakeSearch({"EVs in India Market": [hit("https://a.com")]})
    update = make_search_node(fake)(state_with(outline(MARKET)))
    section = Section(title="Market", claims=[Claim(text="Sales grew.", source_ids=["S1"])])
    report = Report(topic=TOPIC, sections=[section], sources=update["sources"])
    assert [s.id for s in report.references()] == ["S1"]


# ---------------------------------------------------------------- which sections


def test_already_searched_sections_are_skipped():
    fake = FakeSearch({"EVs in India Policy": [hit("https://d.com")]})
    done = {"market": SectionSources(queries=["q"], source_ids=[])}
    update = make_search_node(fake)(state_with(outline(MARKET, POLICY), section_sources=done))
    assert list(update["section_sources"]) == ["policy"]
    assert all("Market" not in query for query, _ in fake.calls)


def test_nothing_to_search_returns_no_update():
    done = {"market": SectionSources()}
    fake = FakeSearch()
    assert make_search_node(fake)(state_with(outline(MARKET), section_sources=done)) == {}
    assert fake.calls == []


def test_no_outline_returns_no_update():
    fake = FakeSearch()
    assert make_search_node(fake)(new_research_state(TOPIC)) == {}
    assert fake.calls == []


# ---------------------------------------------------------------- failures


def test_failed_query_is_logged_and_the_other_query_still_runs():
    fake = FakeSearch(
        {
            "EVs in India Market": SearchError("All search providers failed"),
            "EVs in India 2025 sales volume": [hit("https://c.com")],
        }
    )
    update = make_search_node(fake)(state_with(outline(MARKET)))
    assert update["section_sources"]["market"].source_ids == ["S1"]
    assert [(e.node, e.message) for e in update["errors"]] == [
        ("search", "[market] All search providers failed")
    ]


def test_section_whose_queries_all_fail_is_retried_on_next_run():
    fake = FakeSearch({q: SearchError("rate limited") for q in build_queries(TOPIC, MARKET)})
    node = make_search_node(fake)
    state = state_with(outline(MARKET))
    first = node(state)
    assert "section_sources" not in first  # not marked as searched
    assert [e.message for e in first["errors"]] == ["[market] rate limited", "[market] rate limited"]

    fake.results = {"EVs in India Market": [hit("https://a.com")]}
    second = node(state)
    assert second["section_sources"]["market"].source_ids == ["S1"]


def test_section_without_sources_is_logged():
    update = make_search_node(FakeSearch())(state_with(outline(MARKET)))
    assert update["section_sources"]["market"] == SectionSources(
        queries=["EVs in India Market", "EVs in India 2025 sales volume"], source_ids=[]
    )
    assert [e.message for e in update["errors"]] == ["[market] no sources found"]
    assert "sources" not in update and "version" not in update


def test_config_error_propagates():
    fake = FakeSearch({"EVs in India Market": ConfigError("No usable search provider configured.")})
    with pytest.raises(ConfigError):
        make_search_node(fake)(state_with(outline(MARKET)))


def test_invalid_node_arguments_are_rejected():
    with pytest.raises(ValueError):
        make_search_node(FakeSearch(), queries_per_section=0)
    with pytest.raises(ValueError):
        make_search_node(FakeSearch(), results_per_query=0)


def test_default_node_uses_configured_search(monkeypatch):
    calls = []

    def fake_search(query, k):
        calls.append(query)
        return [hit("https://a.com")]

    monkeypatch.setattr(search_module, "_web_search", REAL_WEB_SEARCH)  # undo conftest's offline stub
    monkeypatch.setattr("tools.search.search", fake_search)  # ...but keep the network faked
    update = search_module.search(state_with(outline(POLICY)))
    assert calls == ["EVs in India Policy", "EVs in India FAME II subsidy"]
    assert list(update["sources"]) == ["S1"]


# ---------------------------------------------------------------- graph


def test_graph_uses_real_search_node_by_default():
    assert DEFAULT_NODES["search"] is search_module.search


def planner_with(out: Outline):
    def planner(state):
        return {
            "outline": out,
            "sections": Overwrite(out.to_sections()),
            "section_sources": Overwrite({}),
        }

    return planner


def test_graph_run_collects_sources_per_section():
    fake = FakeSearch({"EVs in India Market": [hit("https://a.com")], "EVs in India Policy": [hit("https://b.com")]})
    graph = build_research_graph({"planner": planner_with(outline(MARKET, POLICY)), "search": make_search_node(fake)})
    result = graph.invoke(new_research_state(TOPIC))

    assert list(result["sources"]) == ["S1", "S2"]
    assert result["section_sources"]["market"].source_ids == ["S1"]
    assert result["section_sources"]["policy"].source_ids == ["S2"]
    assert result["version"] == 2  # search + stub writer


def test_researching_one_section_keeps_other_ids():
    """HITL: delete one section's entry and run search again; only it is re-searched."""
    fake = FakeSearch({"EVs in India Market": [hit("https://a.com")], "EVs in India Policy": [hit("https://b.com")]})
    node = make_search_node(fake)
    state = state_with(outline(MARKET, POLICY))
    first = node(state)
    state.update(sources=first["sources"], section_sources=first["section_sources"])

    fake.results["EVs in India Policy"] = [hit("https://b.com"), hit("https://c.com")]
    del state["section_sources"]["policy"]
    second = node(state)

    assert list(second["section_sources"]) == ["policy"]
    assert second["section_sources"]["policy"].source_ids == ["S2", "S3"]
    assert list(second["sources"]) == ["S3"]


def test_replanning_clears_old_section_sources():
    fake = FakeSearch({"EVs in India Market": [hit("https://a.com")], "EVs in India Policy": [hit("https://b.com")]})
    plans = iter([outline(MARKET), outline(POLICY)])

    def planner(state):
        return planner_with(next(plans))(state)

    graph = build_research_graph({"planner": planner, "search": make_search_node(fake)}, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "1"}}
    graph.invoke(new_research_state(TOPIC), config)
    result = graph.invoke(new_research_state(TOPIC), config)
    assert list(result["section_sources"]) == ["policy"]


def test_stub_planner_resets_section_sources():
    update = stubs.planner(new_research_state(TOPIC))
    assert update["section_sources"].value == {}


def test_section_sources_survive_checkpointing():
    fake = FakeSearch({"EVs in India Market": [hit("https://a.com")]})
    checkpointer = InMemorySaver(serde=checkpoint_serde())
    graph = build_research_graph(
        {"planner": planner_with(outline(MARKET)), "search": make_search_node(fake)}, checkpointer=checkpointer
    )
    config = {"configurable": {"thread_id": "t"}}
    graph.invoke(new_research_state(TOPIC), config)
    saved = graph.get_state(config).values
    assert isinstance(saved["section_sources"]["market"], SectionSources)
    assert saved["sources"]["S1"].id == "S1"
