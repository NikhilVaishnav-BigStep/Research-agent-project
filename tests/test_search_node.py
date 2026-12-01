"""Search node tests (T008) with a fake search function; no network calls are made."""

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Overwrite

from agents.research import search as search_module
from agents.research import stubs
from agents.research.graph import DEFAULT_NODES, build_research_graph
from agents.research.search import (
    MAX_QUERIES_PER_SECTION,
    MAX_QUERY_CHARS,
    MIN_SOURCES_PER_SECTION,
    QUERIES_PER_SECTION,
    build_queries,
    make_search_node,
    query_candidates,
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


def hits(*names: str) -> list[SearchResult]:
    return [hit(f"https://{name}.com") for name in names]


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

    @property
    def queries(self) -> list[str]:
        return [query for query, _ in self.calls]


def outline(*sections: OutlineSection) -> Outline:
    return Outline(topic=TOPIC, sections=list(sections))


MARKET = OutlineSection(title="Market", subtopics=["2025 sales volume", "top manufacturers"])
POLICY = OutlineSection(title="Policy", subtopics=["FAME II subsidy"])
MARKET_QUERIES = [
    "EVs in India Market",
    "EVs in India 2025 sales volume",
    "EVs in India top manufacturers",
    "EVs in India Market overview",
]
POLICY_QUERIES = ["EVs in India Policy", "EVs in India FAME II subsidy", "EVs in India Policy overview"]


def state_with(out: Outline, **extra):
    state = new_research_state(TOPIC)
    state.update(outline=out, sections=out.to_sections(), **extra)
    return state


def sources_for(*ids_and_names: tuple[str, str]) -> dict[str, Source]:
    return {sid: Source(id=sid, url=f"https://{name}.com", title=name) for sid, name in ids_and_names}


# ---------------------------------------------------------------- queries


def test_defaults_match_the_ticket():
    assert QUERIES_PER_SECTION == 2
    assert MIN_SOURCES_PER_SECTION == 3
    assert MAX_QUERIES_PER_SECTION >= QUERIES_PER_SECTION


def test_two_queries_per_section_title_then_subtopic():
    assert build_queries(TOPIC, MARKET) == MARKET_QUERIES[:2]


def test_candidates_are_title_subtopics_description_then_overview():
    section = OutlineSection(title="Market", description="Sales and share.", subtopics=["2025 sales"])
    assert query_candidates(TOPIC, section) == [
        "EVs in India Market",
        "EVs in India 2025 sales",
        "EVs in India Sales and share.",
        "EVs in India Market overview",
    ]


def test_query_does_not_repeat_topic_already_in_subtopic():
    section = OutlineSection(title="Outlook", subtopics=["EVs in India by 2030"])
    assert build_queries(TOPIC, section) == ["EVs in India Outlook", "EVs in India by 2030"]


def test_duplicate_and_blank_candidates_are_skipped():
    section = OutlineSection(title="Market", subtopics=["  ", "market", "Prices  in\n2025"])
    assert build_queries(TOPIC, section) == ["EVs in India Market", "EVs in India Prices in 2025"]


def test_section_without_subtopics_falls_back_to_its_description():
    """Review #2: outline edits (T017) can leave a section without subtopics."""
    section = OutlineSection(title="Charging", description="Public charger network size.")
    assert build_queries(TOPIC, section) == ["EVs in India Charging", "EVs in India Public charger network size."]


def test_section_with_only_a_title_still_gets_two_queries():
    assert build_queries(TOPIC, OutlineSection(title="Charging")) == [
        "EVs in India Charging",
        "EVs in India Charging overview",
    ]


def test_long_queries_are_truncated_at_a_word_boundary():
    section = OutlineSection(title="Market", subtopics=["word " * 200])
    query = build_queries(TOPIC, section)[1]
    assert len(query) <= MAX_QUERY_CHARS
    assert query.endswith("word")


# ---------------------------------------------------------------- source IDs (minimum disabled)


def test_sources_get_sequential_ids_in_first_seen_order():
    fake = FakeSearch(
        {
            "EVs in India Market": hits("a", "b"),
            "EVs in India 2025 sales volume": hits("c"),
            "EVs in India Policy": hits("d"),
        }
    )
    update = make_search_node(fake, min_sources=1)(state_with(outline(MARKET, POLICY)))

    assert list(update["sources"]) == ["S1", "S2", "S3", "S4"]
    assert [str(s.url) for s in update["sources"].values()] == [
        "https://a.com/", "https://b.com/", "https://c.com/", "https://d.com/",
    ]
    assert all(s.id == sid for sid, s in update["sources"].items())
    assert update["section_sources"] == {
        "market": SectionSources(queries=MARKET_QUERIES[:2], source_ids=["S1", "S2", "S3"]),
        "policy": SectionSources(queries=POLICY_QUERIES[:2], source_ids=["S4"]),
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
    update = make_search_node(fake, min_sources=1)(state_with(outline(MARKET)))
    assert list(update["sources"]) == ["S1", "S2"]
    assert update["section_sources"]["market"].source_ids == ["S1", "S2"]


def test_same_url_in_two_sections_is_one_source_listed_under_both():
    fake = FakeSearch({"EVs in India Market": hits("shared"), "EVs in India Policy": hits("shared")})
    update = make_search_node(fake, min_sources=1)(state_with(outline(MARKET, POLICY)))
    assert list(update["sources"]) == ["S1"]
    assert update["section_sources"]["market"].source_ids == ["S1"]
    assert update["section_sources"]["policy"].source_ids == ["S1"]


def test_ids_are_stable_across_runs():
    """Known URLs keep their ID; new URLs continue after the highest S<n>."""
    existing = {
        **sources_for(("S1", "a"), ("S7", "b")),
        "src_legacy": Source(url="https://legacy.com", title="L"),
    }
    fake = FakeSearch({"EVs in India Policy": hits("b", "new", "legacy")})
    update = make_search_node(fake)(state_with(outline(POLICY), sources=existing))

    assert list(update["sources"]) == ["S8"]  # only the new URL is returned
    assert update["section_sources"]["policy"].source_ids == ["S7", "S8", "src_legacy"]


def test_sources_can_be_cited_in_a_report():
    fake = FakeSearch({"EVs in India Market": hits("a", "b", "c")})
    update = make_search_node(fake)(state_with(outline(MARKET)))
    section = Section(title="Market", claims=[Claim(text="Sales grew.", source_ids=["S1", "S3"])])
    report = Report(topic=TOPIC, sections=[section], sources=update["sources"])
    assert [s.id for s in report.references()] == ["S1", "S3"]


# ---------------------------------------------------------------- minimum sources (review #1)


def test_extra_queries_run_until_three_unique_sources():
    fake = FakeSearch(
        {
            "EVs in India Market": hits("a", "b"),
            "EVs in India 2025 sales volume": hits("b"),  # duplicate: still 2 unique
            "EVs in India top manufacturers": hits("c"),
        }
    )
    update = make_search_node(fake)(state_with(outline(MARKET)))
    assert fake.queries == MARKET_QUERIES[:3]  # stopped once 3 were found
    assert update["section_sources"]["market"] == SectionSources(
        queries=MARKET_QUERIES[:3], source_ids=["S1", "S2", "S3"]
    )
    assert "errors" not in update


def test_both_queries_run_even_when_the_first_finds_enough():
    fake = FakeSearch({"EVs in India Market": hits("a", "b", "c", "d")})
    update = make_search_node(fake)(state_with(outline(MARKET)))
    assert fake.queries == MARKET_QUERIES[:2]
    assert len(update["section_sources"]["market"].source_ids) == 4


def test_shortfall_after_max_queries_is_logged():
    fake = FakeSearch({query: hits("only") for query in MARKET_QUERIES})
    update = make_search_node(fake)(state_with(outline(MARKET)))
    assert fake.queries == MARKET_QUERIES  # MAX_QUERIES_PER_SECTION = 4
    assert update["section_sources"]["market"].source_ids == ["S1"]
    assert [e.message for e in update["errors"]] == [
        "[market] found 1 of 3 required unique sources; the section will be searched again on the next run"
    ]


def test_extra_queries_stop_when_candidates_run_out():
    fake = FakeSearch()
    make_search_node(fake)(state_with(outline(POLICY)))
    assert fake.queries == POLICY_QUERIES  # only 3 distinct candidates


def test_max_queries_caps_extra_queries():
    fake = FakeSearch()
    make_search_node(fake, max_queries=2)(state_with(outline(MARKET)))
    assert fake.queries == MARKET_QUERIES[:2]


def test_a_source_shared_with_another_section_counts_for_both():
    fake = FakeSearch({"EVs in India Market": hits("a", "b", "c"), "EVs in India Policy": hits("c", "d", "e")})
    update = make_search_node(fake)(state_with(outline(MARKET, POLICY)))
    assert update["section_sources"]["policy"].source_ids == ["S3", "S4", "S5"]
    assert "errors" not in update


# ---------------------------------------------------------------- which sections / retries (review #3)


def test_complete_sections_are_skipped():
    fake = FakeSearch({"EVs in India Policy": hits("d", "e", "f")})
    done = {"market": SectionSources(queries=["q"], source_ids=["S1", "S2", "S3"])}
    existing = sources_for(("S1", "a"), ("S2", "b"), ("S3", "c"))
    update = make_search_node(fake)(state_with(outline(MARKET, POLICY), section_sources=done, sources=existing))
    assert list(update["section_sources"]) == ["policy"]
    assert not any("Market" in query for query in fake.queries)


def test_empty_result_section_is_retried_on_the_next_run():
    fake = FakeSearch()
    node = make_search_node(fake)
    state = state_with(outline(MARKET))
    first = node(state)
    assert first["section_sources"]["market"].source_ids == []
    assert "found 0 of 3" in first["errors"][0].message
    state["section_sources"].update(first["section_sources"])

    fake.results = {"EVs in India Market": hits("a", "b", "c")}
    second = node(state)
    assert second["section_sources"]["market"].source_ids == ["S1", "S2", "S3"]
    assert "errors" not in second


def test_retry_keeps_earlier_sources_and_their_ids():
    existing = sources_for(("S1", "a"))
    partial = {"policy": SectionSources(queries=["EVs in India Policy"], source_ids=["S1"])}
    fake = FakeSearch({"EVs in India Policy": hits("a", "b"), "EVs in India FAME II subsidy": hits("c")})
    update = make_search_node(fake)(state_with(outline(POLICY), sources=existing, section_sources=partial))

    assert update["section_sources"]["policy"] == SectionSources(
        queries=POLICY_QUERIES[:2], source_ids=["S1", "S2", "S3"]  # no duplicate query
    )
    assert list(update["sources"]) == ["S2", "S3"]


def test_section_whose_queries_all_fail_is_retried_on_next_run():
    fake = FakeSearch({q: SearchError("rate limited") for q in POLICY_QUERIES})
    node = make_search_node(fake)
    state = state_with(outline(POLICY))
    first = node(state)
    assert first["section_sources"]["policy"].source_ids == []
    assert [e.message for e in first["errors"]][:3] == ["[policy] rate limited"] * 3
    assert "found 0 of 3" in first["errors"][-1].message
    state["section_sources"].update(first["section_sources"])

    fake.results = {"EVs in India Policy": hits("a", "b", "c")}
    assert node(state)["section_sources"]["policy"].source_ids == ["S1", "S2", "S3"]


def test_nothing_to_search_returns_no_update():
    done = {"market": SectionSources(source_ids=["S1", "S2", "S3"])}
    fake = FakeSearch()
    assert make_search_node(fake)(state_with(outline(MARKET), section_sources=done)) == {}
    assert fake.calls == []


def test_no_outline_returns_no_update():
    fake = FakeSearch()
    assert make_search_node(fake)(new_research_state(TOPIC)) == {}
    assert fake.calls == []


# ---------------------------------------------------------------- failures


def test_failed_query_is_logged_and_the_other_queries_still_run():
    fake = FakeSearch(
        {
            "EVs in India Market": SearchError("All search providers failed"),
            "EVs in India 2025 sales volume": hits("c", "d", "e"),
        }
    )
    update = make_search_node(fake)(state_with(outline(MARKET)))
    assert update["section_sources"]["market"].source_ids == ["S1", "S2", "S3"]
    assert [(e.node, e.message) for e in update["errors"]] == [
        ("search", "[market] All search providers failed")
    ]


def test_config_error_propagates():
    fake = FakeSearch({"EVs in India Market": ConfigError("No usable search provider configured.")})
    with pytest.raises(ConfigError):
        make_search_node(fake)(state_with(outline(MARKET)))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"queries_per_section": 0},
        {"results_per_query": 0},
        {"min_sources": 0},
        {"queries_per_section": 3, "max_queries": 2},
    ],
)
def test_invalid_node_arguments_are_rejected(kwargs):
    with pytest.raises(ValueError):
        make_search_node(FakeSearch(), **kwargs)


def test_default_node_uses_configured_search(monkeypatch):
    calls = []

    def fake_search(query, k):
        calls.append(query)
        return hits("a", "b", "c")

    monkeypatch.setattr(search_module, "_web_search", REAL_WEB_SEARCH)  # undo conftest's offline stub
    monkeypatch.setattr("tools.search.search", fake_search)  # ...but keep the network faked
    update = search_module.search(state_with(outline(POLICY)))
    assert calls == POLICY_QUERIES[:2]
    assert list(update["sources"]) == ["S1", "S2", "S3"]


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
    fake = FakeSearch({"EVs in India Market": hits("a", "b", "c"), "EVs in India Policy": hits("d", "e", "f")})
    graph = build_research_graph(
        {
            "planner": planner_with(outline(MARKET, POLICY)),
            "search": make_search_node(fake),
            "writer": stubs.writer,
        }
    )
    result = graph.invoke(new_research_state(TOPIC))

    assert list(result["sources"]) == ["S1", "S2", "S3", "S4", "S5", "S6"]
    assert result["section_sources"]["market"].source_ids == ["S1", "S2", "S3"]
    assert result["section_sources"]["policy"].source_ids == ["S4", "S5", "S6"]
    assert result["version"] == 2  # search + stub writer


def test_researching_one_section_keeps_other_ids():
    """HITL: delete one section's entry and run search again; only it is re-searched."""
    fake = FakeSearch({"EVs in India Market": hits("a", "b", "c"), "EVs in India Policy": hits("d", "e", "f")})
    node = make_search_node(fake)
    state = state_with(outline(MARKET, POLICY))
    first = node(state)
    state.update(sources=first["sources"], section_sources=first["section_sources"])

    fake.results["EVs in India Policy"] = hits("d", "g", "e")
    del state["section_sources"]["policy"]
    second = node(state)

    assert list(second["section_sources"]) == ["policy"]
    assert second["section_sources"]["policy"].source_ids == ["S4", "S7", "S5"]
    assert list(second["sources"]) == ["S7"]


def test_replanning_clears_old_section_sources():
    fake = FakeSearch({"EVs in India Market": hits("a", "b", "c"), "EVs in India Policy": hits("d", "e", "f")})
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
    fake = FakeSearch({"EVs in India Market": hits("a", "b", "c")})
    checkpointer = InMemorySaver(serde=checkpoint_serde())
    graph = build_research_graph(
        {"planner": planner_with(outline(MARKET)), "search": make_search_node(fake)}, checkpointer=checkpointer
    )
    config = {"configurable": {"thread_id": "t"}}
    graph.invoke(new_research_state(TOPIC), config)
    saved = graph.get_state(config).values
    assert isinstance(saved["section_sources"]["market"], SectionSources)
    assert saved["sources"]["S1"].id == "S1"
