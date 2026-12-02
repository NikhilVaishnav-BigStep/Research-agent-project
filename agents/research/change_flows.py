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
from core.models import Claim, Section, SectionStatus, Source

APPEND_TYPES: frozenset[str] = frozenset({"add_subtopic", "expand_section"})
REPLACE_TYPE = "replace_sources"
# Sites where anyone can post: treated as weak sources, and not used as replacements.
LOW_TRUST_DOMAINS: frozenset[str] = frozenset(
    {
        "reddit.com", "quora.com", "medium.com", "blogspot.com", "wordpress.com", "tumblr.com",
        "pinterest.com", "facebook.com", "instagram.com", "x.com", "twitter.com", "tiktok.com",
        "youtube.com", "fandom.com", "answers.com", "stackexchange.com", "substack.com",
    }
)
THIN_TEXT_CHARS = 500  # a source whose stored page text is shorter than this is weak
EXPAND_QUERY_SUFFIXES: tuple[str, ...] = ("in depth analysis", "statistics and data")


# --- which sources are weak ---------------------------------------------------------------


def is_low_trust_url(url: str) -> bool:
    """True for a page on a LOW_TRUST_DOMAINS site (or one of its subdomains)."""
    host = (urlsplit(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in LOW_TRUST_DOMAINS)


def is_low_trust(source: Source) -> bool:
    return is_low_trust_url(str(source.url))


def weak_sources(state: ResearchState, section_id: str) -> list[str]:
    """The sources a section cites that count as weak, in citation order.

    Weak: on a low-trust site (`LOW_TRUST_DOMAINS`), stored page text shorter than
    THIN_TEXT_CHARS, or found unsupported by verify for some claim of this section. If
    none of the cited sources is weak by these rules, all of them are: the user asked
    for them to be replaced. Sources verify found unsupported for this section that it
    no longer cites (their claims were dropped) are added too, so a re-search can't
    bring them back.
    """
    section = (state.get("sections") or {}).get(section_id)
    if section is None:
        return []
    sources = state.get("sources") or {}
    verification = (state.get("verification") or {}).get(section_id)
    unsupported = {
        check.source_id
        for claim in (verification.claims if verification else [])
        for check in claim.checks
        if not check.supported
    }
    cited = section.source_ids
    weak = [
        sid
        for sid in cited
        if sid in unsupported
        or sid not in sources
        or is_low_trust(sources[sid])
        or len(sources[sid].content.strip()) < THIN_TEXT_CHARS
    ]
    weak = weak or list(cited)
    rejected_earlier = [sid for sid in sorted(unsupported) if sid not in weak]
    return weak + rejected_earlier


# --- what a flow searches ------------------------------------------------------------------


def _clean(text: str) -> str:
    return " ".join(text.split())


def flow_queries(topic: str, entry: OutlineSection, change: ChangeRequest, ran: Iterable[str]) -> list[str]:
    """The extra queries a change runs for one target section (all of them are run).

    add_subtopic: the subtopic, then the subtopic within the section title.
    expand_section: the section's query candidates not run yet, then depth queries.
    replace_sources: the section's query candidates (searched afresh, weak ones excluded).
    """
    from agents.research.search import _truncate, _with_topic, query_candidates  # no import cycle

    topic = _clean(topic)
    done = {q.casefold() for q in ran}
    if change.change_type == "add_subtopic":
        subtopic = _clean(change.subtopic)
        texts = [subtopic, f"{entry.title} {subtopic}"] if subtopic else []
        candidates = [_truncate(_with_topic(topic, t)) for t in texts]
    elif change.change_type == "expand_section":
        extra = [_truncate(_with_topic(topic, f"{entry.title} {s}")) for s in EXPAND_QUERY_SUFFIXES]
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
) -> tuple[ChangeRequest, ResearchState]:
    """The change as the subgraph sees it, and the sub-state holding only `targets`.

    Every flow: the targets' outline entries (add_subtopic: with the subtopic), all the
    report's sources (so new sources continue the `S<n>` numbering), and the change in
    `pending_change`. Append flows keep each `VERIFIED` target's claims, status and found
    sources (`base_claims` records the claims; any other target starts empty); replace_sources and unsupported types reset the
    targets to planned with nothing found, and replace_sources records the weak sources
    to exclude (`replaced_sources`).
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
        sections = {
            sid: state["sections"][sid]
            if state["sections"][sid].status == SectionStatus.VERIFIED
            else entries[sid].to_section()
            for sid in targets
        }
        sub["sections"] = sections
        sub["section_sources"] = {sid: found[sid] for sid in targets if sid in found}
        change = change.model_copy(update={"base_claims": {sid: list(s.claims) for sid, s in sections.items()}})
    else:
        sub["sections"] = {sid: entries[sid].to_section() for sid in targets}
        if change.change_type == REPLACE_TYPE:
            change = change.model_copy(update={"replaced_sources": {sid: weak_sources(state, sid) for sid in targets}})
    sub["pending_change"] = change
    return change, sub


def updated_outline(state: ResearchState, change: ChangeRequest, updated: Sequence[str]) -> Outline | None:
    """The main outline after an add_subtopic flow updated `updated`, or None if unchanged."""
    outline = state.get("outline")
    if outline is None or change.change_type != "add_subtopic" or not updated:
        return None
    sections = [with_subtopic(e, change.subtopic) if e.id in updated else e for e in outline.sections]
    return None if sections == outline.sections else outline.model_copy(update={"sections": sections})
