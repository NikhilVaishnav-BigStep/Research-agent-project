"""Change flows (T019): add a subtopic, expand a section, replace weak sources.

The brief's three change requests, built on T018's section-level update subgraph
(agents/research/feedback.py). The router classifies a request and picks its target
sections; `prepare_change` turns it into the sub-state the subgraph runs on, and the
search, writer and verify nodes read the change (`state["pending_change"]`) to do
the flow's part for the targeted sections only:

* **add_subtopic** ("Add a subtopic on government policy."): the subtopic is added to
  the section's outline entry. The section keeps its verified paragraphs; search runs
  queries for the subtopic (`flow_queries`), the writer adds paragraphs that cover it
  from the sources found (`writer.extend_section`, prompt `prompts/extend.md`), and
  verify checks only the new paragraphs.
* **expand_section** ("Make section 3 more detailed."): the same append flow, with
  the section's query candidates it has not run yet plus two depth queries, and new
  paragraphs that add detail the kept ones don't have.
* **replace_sources** ("Replace the weak sources in section 2."): the section's weak
  sources (`weak_sources`) are excluded, the section is searched again without them
  (and without other low-trust pages) and rewritten from scratch, so it cites none of
  them. Other sections keep citing whatever they cite.

In the append flows the kept paragraphs are the section's claims before the change
(`ChangeRequest.base_claims`, set only on the sub-state's copy): the writer adds to
them and verify trusts them, as it does with a verify-loop rewrite (T015). If the
flow adds nothing usable, the section stays exactly as it was.
"""

from collections.abc import Iterable, Sequence
from urllib.parse import urlsplit

from agents.research.state import (
    ChangeRequest,
    Outline,
    OutlineSection,
    ResearchState,
    new_research_state,
)
from core.config import get_settings
from core.models import Claim, Section, SectionStatus, Source

APPEND_TYPES: frozenset[str] = frozenset({"add_subtopic", "expand_section"})
REPLACE_TYPE = "replace_sources"
THIN_TEXT_CHARS = 500  # a source whose stored page text is shorter than this is weak
EXPAND_QUERY_SUFFIXES: tuple[str, ...] = ("in depth analysis", "statistics and data")


# --- which sources are weak ---------------------------------------------------------------


def is_low_trust_url(url: str, domains: Iterable[str] | None = None) -> bool:
    """True for a page on a low-trust site (or one of its subdomains). The sites are
    `LOW_TRUST_DOMAINS` from settings unless `domains` is given."""
    if domains is None:
        domains = get_settings().low_trust_domains
    host = (urlsplit(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def is_low_trust(source: Source) -> bool:
    return is_low_trust_url(str(source.url))


def _unsupported(state: ResearchState, section_id: str) -> set[str]:
    """Sources verify found unsupported for some claim of the section, in any round."""
    verification = (state.get("verification") or {}).get(section_id)
    return {
        check.source_id
        for claim in (verification.claims if verification else [])
        for check in claim.checks
        if not check.supported
    }


def weak_by_rules(state: ResearchState, section_id: str) -> list[str]:
    """The cited sources that are weak by the rules, in citation order: on a low-trust
    site (the `LOW_TRUST_DOMAINS` setting), page text shorter than THIN_TEXT_CHARS, or
    found unsupported by verify for this section."""
    section = (state.get("sections") or {}).get(section_id)
    if section is None:
        return []
    sources = state.get("sources") or {}
    unsupported = _unsupported(state, section_id)
    return [
        sid
        for sid in section.source_ids
        if sid in unsupported
        or sid not in sources
        or is_low_trust(sources[sid])
        or len(sources[sid].content.strip()) < THIN_TEXT_CHARS
    ]


def weak_sources(state: ResearchState, section_id: str) -> list[str]:
    """The sources a replace_sources change drops from a section, in citation order.

    The cited sources that are weak by the rules (`weak_by_rules`); if none is, all the
    cited sources (the user asked for them to be replaced; the change record says so).
    Plus the sources verify rejected earlier that the section no longer cites, so a
    re-search can't bring them back.
    """
    section = (state.get("sections") or {}).get(section_id)
    if section is None:
        return []
    weak = weak_by_rules(state, section_id) or list(section.source_ids)
    return weak + [sid for sid in sorted(_unsupported(state, section_id)) if sid not in weak]


# --- what a flow searches ------------------------------------------------------------------


def _clean(text: str) -> str:
    return " ".join(text.split())


def flow_queries(topic: str, entry: OutlineSection, change: ChangeRequest, ran: Iterable[str]) -> list[str]:
    """The extra queries a change runs for one target section (all of them are run).

    add_subtopic: the subtopic, then the subtopic within the section title.
    expand_section: the section's query candidates not run yet, then depth queries.
    replace_sources: the section's query candidates (searched afresh, weak ones excluded).
    """
    from agents.research.search import query_candidates, truncate_query, with_topic  # lazy: no import cycle

    topic = _clean(topic)
    done = {q.casefold() for q in ran}
    if change.change_type == "add_subtopic":
        subtopic = _clean(change.subtopic)
        texts = [subtopic, f"{entry.title} {subtopic}"] if subtopic else []
        candidates = [truncate_query(with_topic(topic, t)) for t in texts]
    elif change.change_type == "expand_section":
        extra = [truncate_query(with_topic(topic, f"{entry.title} {s}")) for s in EXPAND_QUERY_SUFFIXES]
        candidates = [*query_candidates(topic, entry), *extra]
    else:
        candidates = query_candidates(topic, entry)
    queries: list[str] = []
    for query in candidates:
        if query.casefold() not in done:
            done.add(query.casefold())
            queries.append(query)
    return queries


# --- the change, for one section -------------------------------------------------------------


def targets_section(change: ChangeRequest | None, section_id: str) -> bool:
    """True if `change` is a T019 flow (not unsupported) that targets `section_id`."""
    return (
        change is not None
        and section_id in change.section_ids
        and (change.change_type in APPEND_TYPES or change.change_type == REPLACE_TYPE)
    )


def base_claims(change: ChangeRequest | None, section: Section) -> list[Claim] | None:
    """The kept claims of an append flow, if `section` still starts with them; else None."""
    if change is None or change.change_type not in APPEND_TYPES or section.id not in change.base_claims:
        return None
    base = change.base_claims[section.id]
    return base if section.claims[: len(base)] == base else None


def is_append_job(change: ChangeRequest | None, section: Section) -> bool:
    """The writer still has to add to this section (it holds exactly its kept claims)."""
    base = base_claims(change, section)
    return base is not None and section.claims == base


def excluded_sources(change: ChangeRequest | None, section_id: str) -> set[str]:
    """Source IDs a replace flow must not use again for `section_id`."""
    if change is None or change.change_type != REPLACE_TYPE:
        return set()
    return set(change.replaced_sources.get(section_id, []))


def order_for_append(sources: Sequence[Source], kept: Sequence[Claim]) -> list[Source]:
    """Sources for an append flow: ones the kept claims don't cite (new finds) first."""
    cited = {sid for claim in kept for sid in claim.source_ids}
    return [s for s in sources if s.id not in cited] + [s for s in sources if s.id in cited]


# --- the sub-state the update subgraph runs on ---------------------------------------------


def with_subtopic(entry: OutlineSection, subtopic: str) -> OutlineSection:
    """`entry` with `subtopic` added (unless it is already there, ignoring case)."""
    subtopic = _clean(subtopic)
    if not subtopic or subtopic.casefold() in {s.casefold() for s in entry.subtopics}:
        return entry
    return entry.model_copy(update={"subtopics": [*entry.subtopics, subtopic]})


def prepare_change(
    state: ResearchState, change: ChangeRequest, targets: Sequence[str]
) -> tuple[ChangeRequest, ResearchState, list[str]]:
    """The change as the subgraph sees it, the sub-state holding only `targets`, and
    notes for the user (`[<section id>] ...`).

    Every flow: the targets' outline entries (add_subtopic: with the subtopic), all the
    report's sources (so new sources continue the `S<n>` numbering), and the change in
    `pending_change`.

    * Append flows: a `VERIFIED` target keeps its claims, status and found sources, and
      `base_claims` records the claims, so the writer appends to them and verify trusts
      them. Any other target (e.g. its verify call failed) is reset to planned and not
      in `base_claims`, so it gets a normal first draft: unchecked claims are never
      kept, and no draft is replaced by an extension alone.
    * replace_sources (and other types): every target is reset to planned with nothing
      found; replace_sources records the sources to exclude (`replaced_sources`), with a
      note when no source was weak and all of them are replaced.
    """
    outline = state["outline"]
    entries = {entry.id: entry for entry in outline.sections}
    if change.change_type == "add_subtopic":
        entries = {sid: with_subtopic(e, change.subtopic) if sid in targets else e for sid, e in entries.items()}

    sub = new_research_state(state["topic"])
    sub["outline"] = Outline(topic=outline.topic, sections=[entries[sid] for sid in targets])
    sub["sources"] = dict(state.get("sources") or {})

    if change.change_type in APPEND_TYPES:
        found = state.get("section_sources") or {}
        # Only verified claims are kept (and trusted by verify). A target that isn't
        # VERIFIED (e.g. its verify call failed) starts from nothing, so no unchecked
        # claim can pass as kept.
        verified = [sid for sid in targets if state["sections"][sid].status == SectionStatus.VERIFIED]
        sub["sections"] = {
            sid: state["sections"][sid] if sid in verified else entries[sid].to_section() for sid in targets
        }
        sub["section_sources"] = {sid: found[sid] for sid in verified if sid in found}
        change = change.model_copy(update={"base_claims": {sid: list(state["sections"][sid].claims) for sid in verified}})
        notes = [
            f"[{sid}] the section wasn't verified, so it is written afresh instead of extended"
            for sid in targets
            if sid not in verified
        ]
    else:
        sub["sections"] = {sid: entries[sid].to_section() for sid in targets}
        notes = []
        if change.change_type == REPLACE_TYPE:
            change = change.model_copy(update={"replaced_sources": {sid: weak_sources(state, sid) for sid in targets}})
            notes = [
                f"[{sid}] no weak sources found; replacing all its sources"
                for sid in targets
                if state["sections"][sid].source_ids and not weak_by_rules(state, sid)
            ]
    sub["pending_change"] = change
    return change, sub, notes


def updated_outline(state: ResearchState, change: ChangeRequest, updated: Sequence[str]) -> Outline | None:
    """The main outline after an add_subtopic flow updated `updated`, or None if unchanged."""
    outline = state.get("outline")
    if outline is None or change.change_type != "add_subtopic" or not updated:
        return None
    sections = [with_subtopic(e, change.subtopic) if e.id in updated else e for e in outline.sections]
    return None if sections == outline.sections else outline.model_copy(update={"sections": sections})
