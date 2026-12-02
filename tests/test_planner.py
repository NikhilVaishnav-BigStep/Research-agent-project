"""Planner node tests with a fake LLM; no network calls are made."""

import pytest
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Overwrite

from agents.research import planner as planner_module
from agents.research.graph import DEFAULT_RETRY_POLICIES, build_research_graph
from agents.research.planner import (
    MAX_SECTIONS,
    MAX_SUBTOPICS,
    MIN_SECTIONS,
    PROMPT_PATH,
    PlannedSection,
    PlannerError,
    PlannerOutput,
    build_outline,
    generate_outline,
    load_system_prompt,
    make_planner_node,
)
from agents.research.state import Outline, new_research_state
from core.config import ConfigError
from core.models import SectionStatus

SAMPLE_TOPICS = [
    "State of electric two-wheelers in India",
    "Impact of generative AI on software testing",
    "Water scarcity in Sub-Saharan Africa",
]

# The default planner policy without the backoff wait.
FAST_RETRY = {"planner": DEFAULT_RETRY_POLICIES["planner"]._replace(initial_interval=0, jitter=False)}


def plan(n: int = 5, tag: str = "") -> PlannerOutput:
    return PlannerOutput(
        sections=[
            PlannedSection(
                title=f"Section {i}{tag}",
                description=f"What part {i} covers.",
                subtopics=[f"question {i}a{tag}", f"question {i}b{tag}"],
            )
            for i in range(1, n + 1)
        ]
    )


class FakeLLM:
    """Stands in for a chat model. Returns scripted outputs in order (the last one
    repeats); exceptions are raised. Records the messages of every call."""

    def __init__(self, *outputs):
        self.outputs = list(outputs) or [plan()]
        self.calls: list = []

    def with_structured_output(self, schema):
        assert schema is PlannerOutput

        def run(messages):
            self.calls.append(messages)
            out = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
            if isinstance(out, Exception):
                raise out
            return out

        return RunnableLambda(run)


# ---------------------------------------------------------------- prompt


def test_prompt_is_saved_in_prompts_dir():
    assert PROMPT_PATH.parent.name == "prompts"
    prompt = load_system_prompt()
    assert "4 to 6 sections" in prompt
    assert "not overlap" in prompt


def test_llm_gets_system_prompt_and_topic():
    llm = FakeLLM()
    generate_outline("EVs in India", llm)
    system, human = llm.calls[0]
    assert system.content == load_system_prompt()
    assert human.content == "Topic: EVs in India"


# ---------------------------------------------------------------- outline rules


@pytest.mark.parametrize("topic", SAMPLE_TOPICS)
def test_valid_outline_json_for_sample_topics(topic):
    outline = generate_outline(topic, FakeLLM(plan(5)))
    restored = Outline.model_validate_json(outline.model_dump_json())
    assert restored == outline
    assert restored.topic == topic
    assert MIN_SECTIONS <= len(restored.sections) <= MAX_SECTIONS
    assert all(s.subtopics for s in restored.sections)


def test_build_outline_cleans_and_removes_overlap():
    raw = PlannerOutput(
        sections=[
            PlannedSection(title=" Market   Size ", description=" Sales. ", subtopics=["2025 sales", " ", "2025 SALES"]),
            PlannedSection(title="market size", description="duplicate id", subtopics=["other"]),
            PlannedSection(title="Policy", description="Rules.", subtopics=["2025 sales", "FAME-II subsidy"]),
            PlannedSection(title="Charging", description="Infra.", subtopics=["2025 sales"]),  # nothing new left
            PlannedSection(title="!!!", description="no id", subtopics=["x"]),
            PlannedSection(title="Players", description="OEMs.", subtopics=["Ola", "Ather"]),
            PlannedSection(title="Outlook", description="Next.", subtopics=["2030 targets"]),
        ]
    )
    outline = build_outline("EVs", raw)
    assert [s.id for s in outline.sections] == ["market-size", "policy", "players", "outlook"]
    assert outline.sections[0].title == "Market Size"
    assert outline.sections[0].description == "Sales."
    assert outline.sections[0].subtopics == ["2025 sales"]
    assert outline.sections[1].subtopics == ["FAME-II subsidy"]


def test_subtopics_past_the_cap_do_not_block_later_sections():
    """Review #1: a subtopic dropped by the 5-item cap must not count as used."""
    raw = PlannerOutput(
        sections=[
            PlannedSection(title="Market", description="", subtopics=[f"q{j}" for j in range(1, 8)]),  # q6, q7 cut
            PlannedSection(title="Policy", description="", subtopics=["q6"]),
            PlannedSection(title="Players", description="", subtopics=["q7"]),
            PlannedSection(title="Outlook", description="", subtopics=["2030"]),
        ]
    )
    outline = build_outline("t", raw)
    assert [s.id for s in outline.sections] == ["market", "policy", "players", "outlook"]
    assert outline.sections[0].subtopics == ["q1", "q2", "q3", "q4", "q5"]
    assert outline.sections[1].subtopics == ["q6"]


def test_non_english_titles_get_fallback_ids():
    """Review #2: slugify is ASCII-only, so Hindi titles need a fallback ID."""
    titles = ["पृष्ठभूमि", "बाज़ार का आकार", "सरकारी नीति", "भविष्य"]
    raw = PlannerOutput(
        sections=[PlannedSection(title=t, description="", subtopics=[f"प्रश्न {i}"]) for i, t in enumerate(titles)]
    )
    outline = build_outline("भारत में इलेक्ट्रिक दोपहिया", raw)
    assert [s.id for s in outline.sections] == ["section-1", "section-2", "section-3", "section-4"]
    assert [s.title for s in outline.sections] == titles
    assert list(outline.to_sections()) == ["section-1", "section-2", "section-3", "section-4"]


def test_fallback_ids_do_not_clash_with_real_titles():
    raw = PlannerOutput(
        sections=[
            PlannedSection(title="नीति", description="", subtopics=["a"]),  # fallback section-1
            PlannedSection(title="Section 1", description="", subtopics=["b"]),  # slug section-1
            PlannedSection(title="बाज़ार", description="", subtopics=["c"]),
            PlannedSection(title="Outlook", description="", subtopics=["d"]),
        ]
    )
    ids = [s.id for s in build_outline("t", raw).sections]
    assert ids == ["section-1", "section-1-2", "section-3", "outlook"]


def test_punctuation_only_titles_are_dropped():
    raw = plan(4)
    raw.sections.insert(1, PlannedSection(title="!!! ...", description="", subtopics=["x"]))
    assert [s.id for s in build_outline("t", raw).sections] == ["section-1", "section-2", "section-3", "section-4"]


def test_more_than_max_sections_keeps_the_conclusion():
    """Review #4: with 7 sections, the closing section must not be the one cut."""
    titles = ["Background", "Market", "Players", "Policy", "Charging", "Risks", "Outlook"]
    raw = PlannerOutput(
        sections=[PlannedSection(title=t, description="", subtopics=[t + " q"]) for t in titles]
    )
    ids = [s.id for s in build_outline("t", raw).sections]
    assert ids == ["background", "market", "players", "policy", "charging", "outlook"]


def test_build_outline_caps_sections_and_subtopics():
    many = PlannerOutput(
        sections=[
            PlannedSection(title=f"S{i}", description="", subtopics=[f"q{i}-{j}" for j in range(9)])
            for i in range(MAX_SECTIONS + 3)
        ]
    )
    outline = build_outline("t", many)
    assert len(outline.sections) == MAX_SECTIONS
    assert all(len(s.subtopics) == MAX_SUBTOPICS for s in outline.sections)


def test_build_outline_rejects_too_few_sections():
    with pytest.raises(PlannerError):
        build_outline("t", plan(MIN_SECTIONS - 1))


# ---------------------------------------------------------------- LLM output handling


def test_accepts_dict_output():
    outline = generate_outline("t", FakeLLM(plan(4).model_dump()))
    assert len(outline.sections) == 4


@pytest.mark.parametrize("bad", [None, {"sections": "not a list"}])
def test_missing_or_malformed_output_raises_planner_error(bad):
    with pytest.raises(PlannerError):
        generate_outline("t", FakeLLM(bad))


def test_default_llm_comes_from_get_llm(monkeypatch):
    llm = FakeLLM()
    monkeypatch.setattr("core.llm.get_llm", lambda: llm)
    generate_outline("t")
    assert len(llm.calls) == 1


def test_missing_api_key_fails_clearly():
    with pytest.raises(ConfigError):
        generate_outline("t")  # conftest clears all keys


# ---------------------------------------------------------------- node & graph


def test_node_writes_outline_and_planned_sections():
    update = make_planner_node(FakeLLM(plan(4)))(new_research_state("EVs"))
    assert set(update) == {
        "outline", "sections", "section_sources", "verification", "rewrites", "feedback", "changes", "pending_change",
    }
    assert isinstance(update["section_sources"], Overwrite) and update["section_sources"].value == {}
    assert isinstance(update["verification"], Overwrite) and update["verification"].value == {}
    assert isinstance(update["rewrites"], Overwrite) and update["rewrites"].value == {}
    assert isinstance(update["feedback"], Overwrite) and update["feedback"].value == []
    assert isinstance(update["changes"], Overwrite) and update["changes"].value == []
    assert update["pending_change"] is None
    assert isinstance(update["sections"], Overwrite)
    sections = update["sections"].value
    assert list(sections) == [s.id for s in update["outline"].sections]
    assert all(s.status == SectionStatus.PLANNED for s in sections.values())


def test_graph_runs_with_planner():
    result = build_research_graph({"planner": make_planner_node(FakeLLM(plan(4)))}).invoke(
        new_research_state("EVs in India")
    )
    assert len(result["outline"].sections) == 4
    assert list(result["sections"]) == ["section-1", "section-2", "section-3", "section-4"]


def test_graph_uses_real_planner_by_default(monkeypatch):
    llm = FakeLLM(plan(4))
    monkeypatch.setattr("core.llm.get_llm", lambda: llm)
    result = build_research_graph().invoke(new_research_state("EVs"))
    assert len(llm.calls) == 1 and len(result["sections"]) == 4


def test_bad_output_is_retried():
    llm = FakeLLM(None, plan(2), plan(4))  # unusable, too few sections, then good
    graph = build_research_graph({"planner": make_planner_node(llm)}, retry_policies=FAST_RETRY)
    result = graph.invoke(new_research_state("t"))
    assert len(llm.calls) == 3
    assert len(result["sections"]) == 4


def test_default_retry_policy_retries_only_planner_errors():
    """Review #3: only PlannerError is retried by the graph, at most 3 attempts."""
    policy = DEFAULT_RETRY_POLICIES["planner"]
    assert policy.max_attempts == 3
    assert policy.retry_on is PlannerError


class AuthenticationError(Exception):
    """Stands in for a provider SDK's 401 error (a plain Exception subclass)."""


def test_provider_errors_are_not_retried_by_default_policy():
    llm = FakeLLM(AuthenticationError("401 invalid api key"))
    graph = build_research_graph({"planner": make_planner_node(llm)})  # default retry policies
    with pytest.raises(AuthenticationError):
        graph.invoke(new_research_state("t"))
    assert len(llm.calls) == 1


def test_default_policy_gives_up_after_three_bad_outputs():
    llm = FakeLLM(None)
    graph = build_research_graph({"planner": make_planner_node(llm)}, retry_policies=FAST_RETRY)
    with pytest.raises(PlannerError):
        graph.invoke(new_research_state("t"))
    assert len(llm.calls) == 3


def test_config_error_is_not_retried():
    llm = FakeLLM(ConfigError("GROQ_API_KEY is not set."))
    graph = build_research_graph({"planner": make_planner_node(llm)}, retry_policies=FAST_RETRY)
    with pytest.raises(ConfigError):
        graph.invoke(new_research_state("t"))
    assert len(llm.calls) == 1


def test_replanning_drops_old_sections():
    llm = FakeLLM(plan(6), plan(4, tag="b"))
    graph = build_research_graph(
        {"planner": make_planner_node(llm)}, checkpointer=InMemorySaver()
    )
    config = {"configurable": {"thread_id": "1"}}
    graph.invoke(new_research_state("topic A"), config)
    result = graph.invoke(new_research_state("topic B"), config)
    assert list(result["sections"]) == ["section-1b", "section-2b", "section-3b", "section-4b"]


def test_module_exposes_default_node():
    assert callable(planner_module.planner)
