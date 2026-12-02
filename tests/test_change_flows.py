"""Change flows (T019): add a subtopic, expand a section, replace weak sources.

Offline, on a sample report: the real search, reader, writer, verify and update
subgraph, with fake web results, fake page text and fake LLMs.
"""

import re

import pytest
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Overwrite

from agents.research.approval import thread_config
from agents.research.compile import compile_report
from agents.research.change_flows import (
    THIN_TEXT_CHARS,
    flow_queries,
    is_append_job,
    order_for_append,
    weak_sources,
    with_subtopic,
)
from agents.research.feedback import ChangeClassification, latest_change, make_feedback_router, submit_feedback
from agents.research.graph import build_research_graph
from agents.research.reader import make_reader_node
from agents.research.search import make_search_node
from agents.research.state import (
    ChangeRequest,
    CitationCheck,
    ClaimVerification,
    Outline,
    OutlineSection,
    SectionVerification,
    checkpoint_serde,
    new_research_state,
)
from agents.research.verify import ClaimVerdict, SourceVerdict, VerifyJudgement, make_verify_node
from agents.research.writer import (
    ExtendDraft,
    RewriteDraft,
    SectionDraft,
    build_extend_prompt,
    load_extend_prompt,
    make_writer_node,
)
from core.models import Claim, Section, SectionStatus, Source
from tools.search import SearchResult

TOPIC = "EVs in India"
BAD = "WRONG"
LONG_TEXT = "Plenty of readable page text. " * 30  # over THIN_TEXT_CHARS


# ------------------------------------------------------------------------------ fakes


def planner(state):
    outline = Outline(
        topic=state["topic"],
        sections=[
            OutlineSection(title="Background", subtopics=["history"]),
            OutlineSection(title="Market", subtopics=["sales"]),
            OutlineSection(title="Policy", subtopics=["subsidies"]),
        ],
    )
    return {
        "outline": outline,
        "sections": Overwrite(outline.to_sections()),
        "section_sources": Overwrite({}),
        "verification": Overwrite({}),
        "rewrites": Overwrite({}),
        "feedback": Overwrite([]),
        "changes": Overwrite([]),
        "pending_change": None,
    }


class FakeWeb:
    """Three fresh results per query call; `first` = {query word: URL listed first}."""

    def __init__(self, first=None):
        self.queries: list[str] = []
        self.calls: dict[str, int] = {}
        self.first = first or {}

    def search(self, query, k):
        self.queries.append(query)
        call = self.calls[query] = self.calls.get(query, 0) + 1
        slug = re.sub(r"\W+", "-", query.lower()).strip("-")
        urls = [f"https://news.test/{slug}/{call}/{i}" for i in range(3)]
        for word, url in self.first.items():
            if word in query.lower() and call == 1:
                urls = [url, *urls]
        return [SearchResult(title=f"Hit {i}", url=u, provider="fake") for i, u in enumerate(urls)]

    def read(self, url):
        return f"{url}. {LONG_TEXT}"


class WriterLLM:
    """First drafts: one paragraph citing the first source. Extends/rewrites: scripted
    per section title (default: none). Records (kind, title, prompt)."""

    def __init__(self, extends=None, rewrites=None):
        self.extends = extends or {}
        self.rewrites = rewrites or {}
        self.calls: list[tuple[str, str, str]] = []

    def with_structured_output(self, schema):
        kind = {SectionDraft: "draft", ExtendDraft: "extend", RewriteDraft: "rewrite"}[schema]

        def run(messages):
            prompt = messages[1].content
            title = re.search(r"title: (.+)", prompt).group(1)
            self.calls.append((kind, title, prompt))
            if kind == "draft":
                first = re.search(r'<source id="(S\d+)"', prompt).group(1)
                return SectionDraft(paragraphs=[f"{title} basics [{first}]."])
            if kind == "extend":
                assert messages[0].content == load_extend_prompt()
            script = (self.extends if kind == "extend" else self.rewrites).get(title)
            out = script(prompt) if callable(script) else script
            return out or (ExtendDraft() if kind == "extend" else RewriteDraft())

        return RunnableLambda(run, name=f"fake_writer_{kind}")


class VerifyLLM:
    """Supports everything except claims containing BAD; records the claims it is shown."""

    def __init__(self):
        self.asked: list[tuple[str, list[str]]] = []

    def with_structured_output(self, schema):
        def run(messages):
            prompt = messages[1].content
            title = re.search(r"<section>(.+)</section>", prompt).group(1)
            claims = re.findall(r'<claim number="(\d+)" cites="([^"]*)">(.*)</claim>', prompt)
            self.asked.append((title, [text for _, _, text in claims]))
            return VerifyJudgement(
                claims=[
                    ClaimVerdict(
                        claim_number=int(n),
                        sources=[SourceVerdict(source_id=s.strip(), supported=BAD not in t, reason="r") for s in c.split(",")],
                        fully_supported=BAD not in t,
                        reason="ok" if BAD not in t else "not in the passage",
                    )
                    for n, c, t in claims
                ]
            )

        return RunnableLambda(run, name="fake_verify_llm")


class RouterLLM:
    def __init__(self, *outputs):
        self.outputs = list(outputs)

    def with_structured_output(self, schema):
        return RunnableLambda(lambda messages: self.outputs.pop(0), name="fake_router_llm")


def classified(change_type, *numbers, subtopic=""):
    return ChangeClassification(change_type=change_type, section_numbers=list(numbers), subtopic=subtopic, reason="r")


def sample_report(router, web=None, writer=None, verifier=None):
    """A finished three-section report on thread t1, and its graph."""
    web = web or FakeWeb()
    nodes = {
        "planner": planner,
        "search": make_search_node(web.search),
        "reader": make_reader_node(web.read),
        "writer": make_writer_node(writer or WriterLLM()),
        "verify": make_verify_node(verifier or VerifyLLM()),
        "route_feedback": make_feedback_router(router),
    }
    graph = build_research_graph(nodes, checkpointer=InMemorySaver(serde=checkpoint_serde()))
    before = graph.invoke(new_research_state(TOPIC), thread_config("t1"))
    assert all(s.status == SectionStatus.VERIFIED and s.claims for s in before["sections"].values())
    return graph, before


def texts(state, sid):
    return [c.text for c in state["sections"][sid].claims]


def assert_only_target_changed(before, after, target):
    """Done when: the flow touches only the target section."""
    for sid in before["sections"]:
        if sid == target:
            continue
        assert after["sections"][sid] == before["sections"][sid]
        assert after["section_sources"][sid] == before["section_sources"][sid]
        assert after["verification"][sid] == before["verification"][sid]
    outline_before = {e.id: e for e in before["outline"].sections}
    for entry in after["outline"].sections:
        if entry.id != target:
            assert entry == outline_before[entry.id]
    for sid, source in before["sources"].items():
        assert after["sources"][sid] == source  # nothing renumbered or changed
    assert after["version"] == before["version"] + 1


# ------------------------------------------------------------------------------ add a subtopic


def test_add_subtopic_adds_paragraphs_on_it_and_touches_only_that_section():
    web, writer, verifier = FakeWeb(), WriterLLM(), VerifyLLM()

    def extend(prompt):
        new_source = re.search(r'<source id="(S\d+)"', prompt).group(1)
        return ExtendDraft(paragraphs=[f"FAME-II cut EV prices [{new_source}]."])

    writer.extends = {"Policy": extend}
    graph, before = sample_report(RouterLLM(classified("add_subtopic", 3, subtopic="FAME-II subsidies")), web, writer, verifier)
    web.queries.clear()
    verifier.asked.clear()

    after = submit_feedback(graph, "t1", "Add a subtopic on FAME-II subsidies")

    assert web.queries == ["EVs in India FAME-II subsidies", "EVs in India Policy FAME-II subsidies"]
    assert texts(after, "policy")[0] == texts(before, "policy")[0]  # kept as it was
    assert texts(after, "policy")[1].startswith("FAME-II cut EV prices [S")
    new_id = after["sections"]["policy"].claims[1].source_ids[0]
    assert new_id not in before["sources"]  # written from a source found for the subtopic
    assert verifier.asked == [("Policy", ["FAME-II cut EV prices."])]  # only the new paragraph
    policy = next(e for e in after["outline"].sections if e.id == "policy")
    assert policy.subtopics == ["subsidies", "FAME-II subsidies"]
    (kind, _, prompt) = writer.calls[-1]
    assert kind == "extend" and '<change type="add_subtopic">\nsubtopic: FAME-II subsidies\n</change>' in prompt
    assert f"<kept>\n- {texts(before, 'policy')[0]}\n</kept>" in prompt
    assert [(c.text, c.attempt) for c in after["verification"]["policy"].claims] == [
        (texts(before, "policy")[0], 0), ("FAME-II cut EV prices [" + new_id + "].", 1)  # a later round
    ]
    change = latest_change(after)
    assert (change.change_type, change.status, change.updated, change.base_claims) == (
        "add_subtopic", "applied", ["policy"], {}
    )
    assert_only_target_changed(before, after, "policy")


def test_add_subtopic_that_finds_nothing_keeps_the_section_and_outline():
    graph, before = sample_report(RouterLLM(classified("add_subtopic", 3, subtopic="hydrogen trucks")))
    after = submit_feedback(graph, "t1", "Add a subtopic on hydrogen trucks")
    assert after["sections"] == before["sections"]
    assert after["outline"] == before["outline"]
    assert after["version"] == before["version"]
    assert (latest_change(after).status, latest_change(after).kept) == ("failed", ["policy"])
    messages = [e.message for e in after["errors"]]
    assert "[policy] add_subtopic gave no cited paragraph; section kept as it was" in messages


def test_add_subtopic_without_a_subtopic_is_not_searched_or_written():
    web = FakeWeb()
    writer = WriterLLM(extends={"Policy": ExtendDraft(paragraphs=["Generic text [S13]."])})
    graph, before = sample_report(RouterLLM(classified("add_subtopic", 3)), web, writer)
    web.queries.clear()
    writer.calls.clear()
    after = submit_feedback(graph, "t1", "Add a subtopic")
    assert web.queries == [] and writer.calls == []
    assert (latest_change(after).status, latest_change(after).reason) == ("failed", "no subtopic given")
    assert after["sections"] == before["sections"]


def test_unverified_target_gets_a_fresh_draft_not_an_extension():
    """Review (#42): a target left DRAFTED (its verify call failed) must not have its
    unchecked claims trusted, nor be replaced by an extension alone: it is written
    afresh by the normal writer path and verified in full."""
    writer, verifier = WriterLLM(), VerifyLLM()
    graph, before = sample_report(RouterLLM(classified("expand_section", 2)), writer=writer, verifier=verifier)
    unchecked = Claim(text=f"Market {BAD} invented stat [S7].", source_ids=["S7"])
    market = before["sections"]["market"].model_copy(update={"claims": [unchecked], "status": SectionStatus.DRAFTED})
    graph.update_state(thread_config("t1"), {"sections": {"market": market}})
    writer.calls.clear()
    verifier.asked.clear()

    after = submit_feedback(graph, "t1", "Make section 2 more detailed")

    assert [kind for kind, _, _ in writer.calls] == ["draft"]  # write_section, not extend_section
    assert texts(after, "market") == [f"Market basics [{after['sections']['market'].claims[0].source_ids[0]}]."]
    assert after["sections"]["market"].status == SectionStatus.VERIFIED
    assert verifier.asked == [("Market", ["Market basics."])]  # the whole new draft is checked
    report_text = " ".join(c.text for s in compile_report(after).sections for c in s.claims)
    assert BAD not in report_text
    assert latest_change(after).status == "applied"
    notes = [e.message for e in after["errors"]]
    assert "[market] the section wasn't verified, so it is written afresh instead of extended" in notes


def test_replace_with_no_weak_source_says_so():
    """Review (#42): when no source is weak, all are replaced, and the user is told."""
    graph, before = sample_report(RouterLLM(classified("replace_sources", 1)))
    cited = before["sections"]["background"].source_ids
    after = submit_feedback(graph, "t1", "Replace the weak sources in section 1")
    assert latest_change(after).replaced_sources == {"background": list(cited)}
    assert "[background] no weak sources found; replacing all its sources" in [e.message for e in after["errors"]]
    assert not set(cited) & set(after["sections"]["background"].source_ids)


def test_low_trust_domains_come_from_settings(monkeypatch):
    from agents.research.change_flows import is_low_trust_url
    from core.config import get_settings

    assert is_low_trust_url("https://old.reddit.com/r/x")
    assert not is_low_trust_url("https://someone.medium.com/post")  # blogs can be primary sources
    monkeypatch.setenv("LOW_TRUST_DOMAINS", "Medium.com, www.example.org")
    get_settings.cache_clear()
    assert is_low_trust_url("https://someone.medium.com/post")
    assert is_low_trust_url("https://example.org/a")
    assert not is_low_trust_url("https://old.reddit.com/r/x")
    assert is_low_trust_url("https://x.test/a", domains=["x.test"])


def test_provider_error_in_an_append_flow_resumes_from_the_pending_change():
    """Review: like any T018 update, a provider outage fails the run and resumes."""
    calls = []

    def flaky(prompt):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("provider down")
        return ExtendDraft(paragraphs=[f"Deeper [{re.search(r'<source id=.(S[0-9]+)', prompt).group(1)}]."])

    writer = WriterLLM(extends={"Market": flaky})
    graph, before = sample_report(RouterLLM(classified("expand_section", 2)), writer=writer)
    with pytest.raises(ConnectionError):
        submit_feedback(graph, "t1", "Make section 2 more detailed")
    state = graph.get_state(thread_config("t1")).values
    assert state["pending_change"].change_type == "expand_section"
    assert state["sections"] == before["sections"]

    after = graph.invoke(None, thread_config("t1"))
    assert latest_change(after).status == "applied"
    assert texts(after, "market")[1].startswith("Deeper [S")


# ------------------------------------------------------------------------------ expand a section


def test_expand_adds_depth_from_new_queries_and_keeps_the_section():
    web, writer, verifier = FakeWeb(), WriterLLM(), VerifyLLM()
    writer.extends = {
        "Market": lambda p: ExtendDraft(
            paragraphs=[f"Two-wheelers lead sales [{re.search(r'<source id=.(S[0-9]+)', p).group(1)}]."]
        )
    }
    graph, before = sample_report(RouterLLM(classified("expand_section", 2)), web, writer, verifier)
    ran_before = before["section_sources"]["market"].queries
    web.queries.clear()
    verifier.asked.clear()

    after = submit_feedback(graph, "t1", "Make section 2 more detailed")

    assert web.queries == [
        "EVs in India Market overview",
        "EVs in India Market in depth analysis",
        "EVs in India Market statistics and data",
    ]
    assert not set(web.queries) & set(ran_before)  # only queries the section had not run
    old_ids = before["section_sources"]["market"].source_ids
    new_ids = after["section_sources"]["market"].source_ids
    assert new_ids[-len(old_ids):] == old_ids and len(new_ids) > len(old_ids)  # adds, new finds first
    assert len(texts(after, "market")) == 2 and texts(after, "market")[0] == texts(before, "market")[0]
    assert verifier.asked == [("Market", ["Two-wheelers lead sales."])]
    (kind, _, prompt) = writer.calls[-1]
    assert kind == "extend" and "request: Make section 2 more detailed" in prompt
    first_source = re.search(r'<source id="(S\d+)"', prompt).group(1)
    assert first_source not in before["sources"]  # new finds come first
    assert latest_change(after).updated == ["market"]
    assert_only_target_changed(before, after, "market")


def test_expand_paragraph_rejected_by_verify_is_dropped_and_kept_claims_stay_verified():
    writer = WriterLLM(
        extends={"Market": lambda p: ExtendDraft(paragraphs=[f"{BAD} figure [{re.search(r'<source id=.(S[0-9]+)', p).group(1)}]."])}
    )
    verifier = VerifyLLM()
    graph, before = sample_report(RouterLLM(classified("expand_section", 2)), writer=writer, verifier=verifier)
    verifier.asked.clear()
    after = submit_feedback(graph, "t1", "More detail on the market")
    assert after["sections"]["market"] == before["sections"]["market"]
    asked = [claims for title, claims in verifier.asked if title == "Market"]
    assert asked == [[f"{BAD} figure."]]  # the kept claim was never judged again
    assert latest_change(after).status == "failed"


# ------------------------------------------------------------------------------ replace weak sources


def test_replace_sources_drops_weak_sources_and_touches_only_that_section():
    weak_url = "https://www.reddit.com/r/evs/market-thread"
    web = FakeWeb(first={"market": weak_url})
    graph, before = sample_report(RouterLLM(classified("replace_sources", 2)), web)
    weak_id = next(sid for sid, s in before["sources"].items() if str(s.url) == weak_url)
    assert before["sections"]["market"].source_ids == [weak_id]  # the draft cites the reddit page
    web.first = {"market": weak_url}  # the same weak page comes back first again
    web.calls.clear()
    web.queries.clear()

    after = submit_feedback(graph, "t1", "Replace the weak sources in section 2")

    market = after["sections"]["market"]
    assert weak_id not in market.source_ids and market.status == SectionStatus.VERIFIED
    assert weak_id not in after["section_sources"]["market"].source_ids
    assert all("reddit.com" not in str(after["sources"][s].url) for s in after["section_sources"]["market"].source_ids)
    assert after["sources"][weak_id] == before["sources"][weak_id]  # still a report source
    change = latest_change(after)
    assert (change.change_type, change.status, change.replaced_sources) == (
        "replace_sources", "applied", {"market": [weak_id]}
    )
    assert_only_target_changed(before, after, "market")


def test_weak_sources_rules():
    state = new_research_state(TOPIC)
    sources = {
        "S1": Source(id="S1", url="https://gov.example/policy", title="Gov", content=LONG_TEXT),
        "S2": Source(id="S2", url="https://old.reddit.com/r/x", title="Thread", content=LONG_TEXT),
        "S3": Source(id="S3", url="https://site.example/thin", title="Thin", content="Too short."),
        "S4": Source(id="S4", url="https://site.example/off", title="Off", content=LONG_TEXT),
    }
    claims = [Claim(text=f"Fact [{s}].", source_ids=[s]) for s in sources]
    state["sources"] = sources
    state["sections"] = {"policy": Section(title="Policy", claims=claims, status=SectionStatus.VERIFIED)}
    state["verification"] = {
        "policy": SectionVerification(
            claims=[
                ClaimVerification(
                    text="Old [S4].", label="unsupported", reason="r",
                    checks=[CitationCheck(source_id="S4", supported=False, reason="off topic")],
                )
            ]
        )
    }
    assert len(sources["S3"].content) < THIN_TEXT_CHARS
    assert weak_sources(state, "policy") == ["S2", "S3", "S4"]  # low-trust, thin, unsupported
    state["sections"]["policy"] = Section(title="Policy", claims=claims[:1], status=SectionStatus.VERIFIED)
    # Nothing cited is weak: replace what it cites, plus S4, which verify rejected earlier.
    assert weak_sources(state, "policy") == ["S1", "S4"]
    assert weak_sources(state, "missing") == []


# ------------------------------------------------------------------------------ helpers


def test_flow_queries_per_change_type():
    entry = OutlineSection(title="Market", description="Sales and share.", subtopics=["sales"])
    add = ChangeRequest(instruction="x", change_type="add_subtopic", section_ids=["market"], subtopic="  used EVs ")
    expand = ChangeRequest(instruction="x", change_type="expand_section", section_ids=["market"])
    replace = ChangeRequest(instruction="x", change_type="replace_sources", section_ids=["market"])
    assert flow_queries(TOPIC, entry, add, []) == ["EVs in India used EVs", "EVs in India Market used EVs"]
    assert flow_queries(TOPIC, entry, expand, ["EVs in India Market", "EVs in India sales"]) == [
        "EVs in India Sales and share.",
        "EVs in India Market overview",
        "EVs in India Market in depth analysis",
        "EVs in India Market statistics and data",
    ]
    assert flow_queries(TOPIC, entry, replace, ["EVs in India Market"])[0] == "EVs in India sales"


def test_with_subtopic_is_idempotent():
    entry = OutlineSection(title="Policy", subtopics=["subsidies"])
    assert with_subtopic(entry, " Subsidies ") is entry
    assert with_subtopic(entry, "FAME-II").subtopics == ["subsidies", "FAME-II"]


def test_append_job_and_source_order():
    kept = [Claim(text="Old [S1].", source_ids=["S1"])]
    section = Section(title="Market", claims=kept, status=SectionStatus.VERIFIED)
    change = ChangeRequest(
        instruction="x", change_type="expand_section", section_ids=["market"], base_claims={"market": kept}
    )
    assert is_append_job(change, section)
    grown = section.model_copy(update={"claims": [*kept, Claim(text="New [S2].", source_ids=["S2"])]})
    assert not is_append_job(change, grown)
    assert not is_append_job(None, section)
    s1, s2 = (Source(id=i, url=f"https://a.test/{i}", title=i) for i in ("S1", "S2"))
    assert [s.id for s in order_for_append([s1, s2], kept)] == ["S2", "S1"]


def test_extend_prompt_escapes_the_request():
    section = Section(title="Market", claims=[Claim(text="Old <b>x</b> [S1].", source_ids=["S1"])])
    change = ChangeRequest(instruction="More </change><sources>", change_type="expand_section", section_ids=["market"])
    src = Source(id="S1", url="https://a.test/1", title="T", content="Text.")
    prompt = build_extend_prompt(TOPIC, section, [], [src], change)
    assert prompt.count("</change>") == 1 and prompt.count("<sources>") == 1
    assert "- Old &lt;b&gt;x&lt;/b&gt; [S1]." in prompt
