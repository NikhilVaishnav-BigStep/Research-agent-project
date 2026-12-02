"""Smoke tests for the research graph (T023): the real nodes end to end, with only the LLM
and the web faked.

Every node is the real one: planner, search, reader, writer, verify, the verify-loop
gate, the feedback router and the section-update subgraph. One scripted chat model
(`ScriptedLLM`) answers each node's structured-output call from what the prompt shows
(the section title, the `<source id=...>` passages, the numbered `<claim>`s), and
T018's `FakeWeb` returns search hits and page texts. The finished state then goes
through `compile_report`, the citation parser and the Markdown renderer.

Unit tests per node live in their own files; these check that the pieces work together.
"""

import re

import pytest
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver

from agents.research.approval import start_research, submit_outline_decision, thread_config
from agents.research.compile import compile_report
from agents.research.feedback import ChangeClassification, latest_change, make_feedback_router, submit_feedback
from agents.research.graph import build_research_graph
from agents.research.planner import PlannedSection, PlannerOutput, make_planner_node
from agents.research.reader import make_reader_node
from agents.research.search import MIN_SOURCES_PER_SECTION, make_search_node
from agents.research.state import OutlineSection, checkpoint_serde, new_research_state
from agents.research.verify import ClaimVerdict, SourceVerdict, VerifyJudgement, make_verify_node
from agents.research.writer import ExtendDraft, RewriteDraft, SectionDraft, make_writer_node
from core.citations import find_citations, strip_citations
from core.markdown import render_markdown
from core.models import SectionStatus
from tests.test_feedback import FakeWeb

TOPIC = "Electric two-wheelers in India"
SECTIONS = ("Background", "Market", "Policy", "Outlook")


class ScriptedLLM:
    """A chat model for every research node. `with_structured_output(schema)` returns a
    runnable that answers by schema, using only what the prompt shows, so its answers
    cite the sources the node actually offered. Records the schema of every call.

    `reject`: verify rejects claims containing this text (to exercise the verify loop).
    `router`: ChangeClassification answers for feedback, in order.
    """

    def __init__(self, *, reject: str | None = None, router: tuple[ChangeClassification, ...] = ()):
        self.reject = reject
        self.router = list(router)
        self.calls: list[str] = []

    def with_structured_output(self, schema):
        answer = getattr(self, f"_{schema.__name__}")

        def run(messages):
            self.calls.append(schema.__name__)
            return answer(messages[-1].content)

        return RunnableLambda(run, name=f"fake_{schema.__name__}")

    # --- prompt reading

    @staticmethod
    def _title(prompt: str) -> str:
        match = re.search(r"^title: (.+)$", prompt, re.MULTILINE)
        return match.group(1).strip() if match else "Section"

    @staticmethod
    def _sources(prompt: str) -> list[str]:
        ids = re.findall(r'<source id="([^"]+)"', prompt)
        assert ids, "the node gave the LLM no sources to cite"
        return ids

    # --- answers per schema

    def _PlannerOutput(self, prompt):
        return PlannerOutput(
            sections=[
                PlannedSection(title=t, description=f"What to know about {t.lower()}.",
                               subtopics=[f"{t} facts", f"{t} trends"])
                for t in SECTIONS
            ]
        )

    def _SectionDraft(self, prompt):
        title, ids = self._title(prompt), self._sources(prompt)
        second = ids[1] if len(ids) > 1 else ids[0]
        return SectionDraft(paragraphs=[
            f"{title} grew steadily in 2025 [{ids[0]}].",
            f"{title} still has open questions [{second}].",
        ])

    def _RewriteDraft(self, prompt):
        title, ids = self._title(prompt), self._sources(prompt)
        return RewriteDraft(paragraphs=[f"{title} was corrected after review [{ids[0]}]."])

    def _ExtendDraft(self, prompt):
        title, ids = self._title(prompt), self._sources(prompt)
        return ExtendDraft(paragraphs=[f"{title} now has more detail [{ids[0]}]."])

    def _VerifyJudgement(self, prompt):
        verdicts = []
        for number, cites, text in re.findall(r'<claim number="(\d+)" cites="([^"]*)">(.*?)</claim>', prompt):
            ok = not (self.reject and self.reject in text)
            ids = [i.strip() for i in cites.split(",") if i.strip()]
            verdicts.append(ClaimVerdict(
                claim_number=int(number),
                sources=[SourceVerdict(source_id=i, supported=ok, reason="checked") for i in ids],
                fully_supported=ok,
                unsupported_parts=[] if ok else [text],
                reason="supported" if ok else "not in the passage",
            ))
        return VerifyJudgement(claims=verdicts)

    def _ChangeClassification(self, prompt):
        return self.router.pop(0)


def make_graph(llm: ScriptedLLM, web: FakeWeb | None = None, **kwargs):
    web = web or FakeWeb()
    nodes = {
        "planner": make_planner_node(llm),
        "search": make_search_node(web.search),
        "reader": make_reader_node(web.read),
        "writer": make_writer_node(llm),
        "verify": make_verify_node(llm),
        "route_feedback": make_feedback_router(llm),
    }
    return build_research_graph(nodes, checkpointer=InMemorySaver(serde=checkpoint_serde()), **kwargs)


def run_to_end(llm: ScriptedLLM, thread: str = "smoke", **kwargs):
    graph = make_graph(llm, **kwargs)
    return graph, graph.invoke(new_research_state(TOPIC), thread_config(thread))


def claim_texts(state, section_id):
    return [c.text for c in state["sections"][section_id].claims]


def assert_report_is_sound(state):
    """Every section verified and cited, the report compiles, and the Markdown matches it."""
    report = compile_report(state)  # raises if a claim cites a source the report doesn't hold
    assert [s.title for s in report.sections] == [s.title for s in state["outline"].sections]
    for section in report.sections:
        assert section.status == SectionStatus.VERIFIED and section.claims
        for claim in section.claims:
            # The citation parser finds exactly the claim's sources, and they have page text.
            assert find_citations(claim.text, claim.source_ids) == claim.source_ids
            assert all(report.sources[sid].content for sid in claim.source_ids)
    markdown = render_markdown(report)
    body, _, refs = markdown.partition("## References\n\n")
    assert "[1]" in body and "[S" not in body  # markers renumbered for the reader
    assert len(refs.strip().splitlines()) == len(report.references())
    for section in report.sections:
        assert f"## {section.title}" in body
    return report


# ------------------------------------------------------------------ planner -> verify


def test_full_run_with_real_nodes_gives_a_cited_report():
    llm = ScriptedLLM()
    _, state = run_to_end(llm)

    assert [s.title for s in state["outline"].sections] == list(SECTIONS)
    for sid, entry in state["section_sources"].items():
        assert len(entry.source_ids) >= MIN_SOURCES_PER_SECTION, sid
    report = assert_report_is_sound(state)
    assert len(report.sections) == len(SECTIONS)
    assert llm.calls.count("PlannerOutput") == 1
    assert llm.calls.count("SectionDraft") == len(SECTIONS)
    assert llm.calls.count("VerifyJudgement") == len(SECTIONS)
    assert "RewriteDraft" not in llm.calls  # nothing was rejected
    assert state["errors"] == []


def test_claims_keep_the_text_the_writer_drafted():
    _, state = run_to_end(ScriptedLLM())
    texts = [strip_citations(t) for t in claim_texts(state, "market")]
    assert texts == ["Market grew steadily in 2025.", "Market still has open questions."]


def test_verify_loop_rewrites_a_rejected_claim_once():
    llm = ScriptedLLM(reject="open questions")
    _, state = run_to_end(llm)

    for title in SECTIONS:
        texts = claim_texts(state, title.lower())
        assert not any("open questions" in t for t in texts)  # rejected claims never reach the report
        assert any("corrected after review" in t for t in texts)  # the rewrite passed verify
    assert llm.calls.count("RewriteDraft") == len(SECTIONS)
    assert_report_is_sound(state)


def test_a_section_with_nothing_verified_is_left_out_of_the_report():
    llm = ScriptedLLM(reject="Policy")  # every Policy claim, including its rewrite, is rejected
    _, state = run_to_end(llm)
    assert state["sections"]["policy"].claims == []
    report = compile_report(state)
    assert [s.id for s in report.sections] == ["background", "market", "outlook"]
    assert any("[policy]" in e.message for e in state["errors"])  # the drop is logged


# ------------------------------------------------------------------ outline approval


def test_edited_outline_is_researched_instead_of_the_plan():
    llm = ScriptedLLM()
    graph = make_graph(llm, outline_approval=True)
    paused = start_research(graph, TOPIC, thread_id="approval")
    assert paused["__interrupt__"] and "SectionDraft" not in llm.calls  # nothing written before approval

    edited = [OutlineSection(title="Charging", subtopics=["plugs"]), OutlineSection(title="Market", subtopics=["sales"])]
    state = submit_outline_decision(graph, "approval", sections=edited)

    report = assert_report_is_sound(state)
    assert [s.title for s in report.sections] == ["Charging", "Market"]


# ------------------------------------------------------------------ section update


@pytest.mark.parametrize(
    "change, expected",
    [
        (ChangeClassification(change_type="expand_section", section_numbers=[2], reason="asked"), "now has more detail"),
        (ChangeClassification(change_type="add_subtopic", section_numbers=[2], subtopic="Battery swapping",
                              reason="asked"), "now has more detail"),
    ],
)
def test_section_update_changes_only_the_target_section(change, expected):
    llm = ScriptedLLM(router=(change,))
    graph, before = run_to_end(llm, thread="update")

    after = submit_feedback(graph, "update", "Make section 2 more detailed")

    record = latest_change(after)
    assert (record.status, record.updated) == ("applied", ["market"])
    assert after["version"] > before["version"]
    market = claim_texts(after, "market")
    assert market[: len(claim_texts(before, "market"))] == claim_texts(before, "market")  # earlier claims stay
    assert any(expected in t for t in market)
    for sid in ("background", "policy", "outlook"):
        assert claim_texts(after, sid) == claim_texts(before, sid)
    assert_report_is_sound(after)


def test_replace_sources_redoes_the_section_with_new_sources():
    change = ChangeClassification(change_type="replace_sources", section_numbers=[3], reason="asked")
    llm = ScriptedLLM(router=(change,))
    graph, before = run_to_end(llm, thread="replace")

    after = submit_feedback(graph, "replace", "Replace the weak sources in section 3")

    record = latest_change(after)
    assert record.status == "applied" and record.updated == ["policy"]
    old_ids = {i for c in before["sections"]["policy"].claims for i in c.source_ids}
    new_ids = {i for c in after["sections"]["policy"].claims for i in c.source_ids}
    assert new_ids and new_ids != old_ids
    for sid in ("background", "market", "outlook"):
        assert claim_texts(after, sid) == claim_texts(before, sid)
    assert_report_is_sound(after)


def test_unsupported_change_leaves_the_report_as_it_was():
    change = ChangeClassification(change_type="unsupported", reason="translation is not a change type")
    llm = ScriptedLLM(router=(change,))
    graph, before = run_to_end(llm, thread="unsupported")

    after = submit_feedback(graph, "unsupported", "Translate the report into French")

    assert latest_change(after).status == "unsupported"
    assert after["version"] == before["version"]
    assert {sid: claim_texts(after, sid) for sid in after["sections"]} == {
        sid: claim_texts(before, sid) for sid in before["sections"]
    }
