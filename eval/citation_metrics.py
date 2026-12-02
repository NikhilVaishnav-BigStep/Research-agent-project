"""Report metrics: citation validity and groundedness (T040).

    from eval.citation_metrics import citation_metrics

    m = citation_metrics(report)                 # report = compile_report(research_state)
    m.citation_validity.score, m.citation_validity.failing
    m.groundedness.score, m.groundedness.hallucination_rate, m.groundedness.failing

Brief, Module 4:

* **Citation validity**: "Do cited URLs exist, and do they actually support the
  claim?" Every (claim, cited source) pair is one citation. It is valid when the
  source's URL exists *and* the source supports the claim. Score = valid / total (0-1).
* **Groundedness**: "What percentage of claims are supported by retrieved content
  (hallucination rate)?" A claim is grounded when everything it states is backed
  by the passages it cites. Score = grounded / total claims (0-1);
  `hallucination_rate` = 1 - score.

Both come with their failing items (citation or claim, and why), and are 0.0 when the
report has no citations / claims.

How the checks work:

* **URL exists**: a source the reader fetched (non-empty `Source.content`) exists. Any
  other cited URL is requested (`url_exists`: HEAD, then GET if HEAD is refused; only
  public http(s) hosts, every redirect checked as in `tools.fetch`). 404/410, DNS and
  connection errors (and URLs that can't be requested at all) mean it does not exist; 2xx/3xx and 401/403/429 (a page that blocks
  automated access) mean it does. Each URL is checked once per call.
* **Support and groundedness**: an LLM judge (`core.llm.get_llm(temperature=0)` unless
  an `llm` is passed; system prompt `prompts/citation_judge.md`), one call per section,
  reads the claims (markers removed) and the text of the passages they cite. A source
  with no stored text cannot support anything and is not sent. A claim with no
  checkable source is not grounded, without asking the judge.

This judge is separate from the verify node (T014) on purpose: the metrics must work
on a report produced without verify (T045 compares with and without it), and a report
should not be graded by the same prompt that filtered it.

Bad judge output (malformed, or a missing, repeated or unknown verdict) raises
`CitationMetricsError`. Page text and claims are escaped before they go into the
prompt (`agents.research.prompting`), as in the writer and verify nodes.
"""

from collections.abc import Callable, Sequence
from functools import lru_cache

import httpx
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field, ValidationError

from agents.research.prompting import escape_attr, escape_text, one_line
from core.citations import strip_citations
from core.config import PROJECT_ROOT
from core.models import Claim, Report, Section, Source
from tools.fetch import DEFAULT_TIMEOUT, USER_AGENT, FetchError, check_public_url

PROMPT_PATH = PROJECT_ROOT / "prompts" / "citation_judge.md"
# Statuses that mean the page is there but refuses automated access.
_BLOCKED_STATUSES = frozenset({401, 403, 429})
_NOT_FOUND_STATUSES = frozenset({404, 410})
_NO_TEXT = "no page text to check the claim against"


class CitationMetricsError(Exception):
    """The judge did not return usable verdicts."""


# --- what the judge fills in ---------------------------------------------------------


class PassageVerdict(BaseModel):
    source_id: str = Field(description="Id of the cited passage, exactly as given.")
    supports: bool = Field(description="True if the passage states or directly implies a fact of the claim.")
    reason: str = Field(description="One sentence: what the passage says, or what is missing.")


class ClaimJudgement(BaseModel):
    claim_number: int = Field(description="Number of the claim as given (1-based).")
    passages: list[PassageVerdict] = Field(description="One verdict per cited passage.")
    grounded: bool = Field(description="True if every statement of the claim is backed by its cited passages.")
    reason: str = Field(description="One sentence; if not grounded, name the unsupported statement.")


class SectionJudgement(BaseModel):
    claims: list[ClaimJudgement]


# --- results -----------------------------------------------------------------------


class UrlCheck(BaseModel):
    exists: bool
    reason: str = ""


class CitationResult(BaseModel):
    """One citation: a claim citing one source."""

    section_id: str
    claim: str
    source_id: str
    url: str
    exists: bool
    supports: bool
    reason: str

    @property
    def valid(self) -> bool:
        return self.exists and self.supports


class CitationValidityScore(BaseModel):
    score: float = Field(description="Valid citations / citations, 0-1 (0 with no citations).")
    valid: int
    total: int
    failing: list[CitationResult] = Field(description="Citations whose URL is missing or that don't support their claim.")


class ClaimResult(BaseModel):
    section_id: str
    claim: str
    source_ids: list[str]
    grounded: bool
    reason: str


class GroundednessScore(BaseModel):
    score: float = Field(description="Grounded claims / claims, 0-1 (0 with no claims).")
    hallucination_rate: float = Field(
        description="1 - score: share of claims not backed by their sources (0 with no claims)."
    )
    grounded: int
    total: int
    failing: list[ClaimResult] = Field(description="Claims not fully backed by their cited sources.")


class CitationMetrics(BaseModel):
    topic: str
    citation_validity: CitationValidityScore
    groundedness: GroundednessScore


# --- URL check -----------------------------------------------------------------------


def url_exists(
    url: str, *, timeout: float = DEFAULT_TIMEOUT, transport: httpx.BaseTransport | None = None
) -> UrlCheck:
    """Whether `url` exists: HEAD, then GET when HEAD is refused (the body is not read).

    Only public http(s) hosts are requested, every redirect hop included (see
    `tools.fetch.check_public_url`). `transport` is for tests.
    """

    def guard(request: httpx.Request) -> None:
        check_public_url(str(request.url))

    try:
        with httpx.Client(
            follow_redirects=True,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
            event_hooks={"request": [guard]},
            transport=transport,
        ) as client:
            try:
                status: int | None = client.head(url).status_code
            except httpx.TransportError:
                status = None  # some servers break the connection on HEAD
            if status is None or (status >= 400 and status not in _NOT_FOUND_STATUSES):
                # Many servers refuse or mishandle HEAD; ask again with a real GET.
                with client.stream("GET", url) as response:
                    status = response.status_code
    except FetchError as exc:
        return UrlCheck(exists=False, reason=f"not checked: {exc}")
    except httpx.HTTPError as exc:
        return UrlCheck(exists=False, reason=f"unreachable ({type(exc).__name__})")
    except ValueError as exc:  # malformed URL or redirect target (bad port, over-long host label)
        return UrlCheck(exists=False, reason=f"not checked: invalid URL ({type(exc).__name__})")

    if status < 400:
        return UrlCheck(exists=True, reason=f"HTTP {status}")
    if status in _BLOCKED_STATUSES:
        return UrlCheck(exists=True, reason=f"HTTP {status}: page blocks automated access")
    return UrlCheck(exists=False, reason=f"HTTP {status}")


# --- judge ---------------------------------------------------------------------------


@lru_cache
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def _checkable(source: Source | None) -> bool:
    return source is not None and bool(source.content.strip())


def build_prompt(
    section: Section, claims: Sequence[tuple[int, Claim, list[str]]], sources: Sequence[Source]
) -> str:
    """The section's claims (markers removed, cited ids as an attribute) and the cited
    passages, tagged and escaped so page text can't pose as instructions."""
    claim_lines = "\n".join(
        f'<claim number="{n}" cites="{escape_attr(", ".join(ids))}">'
        f"{escape_text(one_line(strip_citations(claim.text, claim.source_ids)))}</claim>"
        for n, claim, ids in claims
    )
    source_blocks = "\n".join(
        f'<source id="{escape_attr(s.id)}" title="{escape_attr(s.title)}">\n'
        f"{escape_text(s.content.strip())}\n</source>"
        for s in sources
    )
    return (
        f"<section>{escape_text(one_line(section.title))}</section>\n\n"
        f"<claims>\n{claim_lines}\n</claims>\n\n"
        f"<sources>\n{source_blocks}\n</sources>"
    )


def _judge(llm: BaseChatModel, prompt: str, config: RunnableConfig | None) -> SectionJudgement:
    messages = [SystemMessage(load_system_prompt()), HumanMessage(prompt)]
    try:
        result = llm.with_structured_output(SectionJudgement).invoke(messages, config=config)
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise CitationMetricsError("citation_judge: LLM returned no structured verdicts")
        return result if isinstance(result, SectionJudgement) else SectionJudgement.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise CitationMetricsError(f"citation_judge: LLM returned malformed verdicts: {exc}") from exc


def _index(
    judgement: SectionJudgement, asked: Sequence[tuple[int, Claim, list[str]]], section_id: str
) -> tuple[dict[int, ClaimJudgement], dict[tuple[int, str], PassageVerdict]]:
    """Verdicts by claim number and by (claim, source); every asked one must be there.
    Passage verdicts for a pair that wasn't asked (a source the claim doesn't cite, or
    one with no text, which the judge never saw) are ignored, so they can't count as
    support. Two verdicts for the same passage count as supporting only if both say so."""
    numbers = [j.claim_number for j in judgement.claims]
    asked_numbers = {n for n, _, _ in asked}
    repeated = sorted({n for n in numbers if numbers.count(n) > 1})
    unknown = sorted(n for n in set(numbers) if n not in asked_numbers)
    if repeated or unknown:
        problem = f"repeated claim(s) {repeated}" if repeated else f"unknown claim(s) {unknown}"
        raise CitationMetricsError(f"citation_judge [{section_id}]: {problem}")

    by_claim = {j.claim_number: j for j in judgement.claims}
    asked_pairs = {(n, sid) for n, _, ids in asked for sid in ids}
    by_pair: dict[tuple[int, str], PassageVerdict] = {}
    for j in judgement.claims:
        for v in j.passages:
            key = (j.claim_number, v.source_id.strip())
            if key not in asked_pairs:
                continue
            if key not in by_pair or not v.supports:
                by_pair[key] = v
    missing = [f"claim {n}" for n in sorted(asked_numbers) if n not in by_claim]
    missing += [f"claim {n} / {sid}" for n, _, ids in asked for sid in ids if (n, sid) not in by_pair]
    if missing:
        raise CitationMetricsError(f"citation_judge [{section_id}]: no verdict for {', '.join(missing)}")
    return by_claim, by_pair


def _judge_report(
    report: Report, llm: BaseChatModel | None, config: RunnableConfig | None
) -> list[tuple[Section, int, Claim, dict[tuple[int, str], PassageVerdict], ClaimJudgement | None]]:
    """One judge call per section with checkable claims. Returns, per claim, its section,
    number, the section's passage verdicts and the claim's verdict (None if unasked)."""
    rows = []
    for section in report.sections:
        numbered = list(enumerate(section.claims, start=1))
        asked = [
            (n, claim, [sid for sid in claim.source_ids if _checkable(report.sources.get(sid))])
            for n, claim in numbered
        ]
        asked = [item for item in asked if item[2]]
        by_claim: dict[int, ClaimJudgement] = {}
        by_pair: dict[tuple[int, str], PassageVerdict] = {}
        if asked:
            if llm is None:
                from core.llm import get_llm  # here so importing this module needs no API key

                llm = get_llm(temperature=0)
            cited = dict.fromkeys(sid for _, _, ids in asked for sid in ids)
            prompt = build_prompt(section, asked, [report.sources[sid] for sid in cited])
            by_claim, by_pair = _index(_judge(llm, prompt, config), asked, section.id)
        rows.extend((section, n, claim, by_pair, by_claim.get(n)) for n, claim in numbered)
    return rows


# --- metrics -----------------------------------------------------------------------


def _ratio(good: int, total: int) -> float:
    return round(good / total, 4) if total else 0.0


def _validity(report: Report, rows, check_url: Callable[[str], UrlCheck]) -> CitationValidityScore:
    url_checks: dict[str, UrlCheck] = {}
    results: list[CitationResult] = []
    for section, n, claim, by_pair, _ in rows:
        for sid in claim.source_ids:
            source = report.sources[sid]  # Report guarantees every cited source is held
            url = str(source.url)
            if source.content.strip():
                exists, why = True, "page was read"
            else:
                if url not in url_checks:
                    url_checks[url] = check_url(url)
                exists, why = url_checks[url].exists, url_checks[url].reason
            verdict = by_pair.get((n, sid))
            supports = verdict is not None and verdict.supports
            support_reason = one_line(verdict.reason) if verdict is not None else _NO_TEXT
            reason = support_reason if exists else f"URL does not exist ({why}); {support_reason}"
            results.append(CitationResult(
                section_id=section.id, claim=claim.text, source_id=sid, url=url,
                exists=exists, supports=supports, reason=reason,
            ))
    valid = sum(r.valid for r in results)
    return CitationValidityScore(
        score=_ratio(valid, len(results)),
        valid=valid,
        total=len(results),
        failing=[r for r in results if not r.valid],
    )


def _groundedness(rows) -> GroundednessScore:
    results: list[ClaimResult] = []
    for section, n, claim, by_pair, verdict in rows:
        supported_any = any(v.supports for (m, _), v in by_pair.items() if m == n)
        if verdict is None:
            grounded, reason = False, f"no cited source has text: {_NO_TEXT}"
        elif verdict.grounded and not supported_any:
            grounded, reason = False, "no cited passage supports the claim"
        else:
            grounded, reason = verdict.grounded, one_line(verdict.reason)
        results.append(ClaimResult(
            section_id=section.id, claim=claim.text, source_ids=list(claim.source_ids),
            grounded=grounded, reason=reason,
        ))
    grounded = sum(r.grounded for r in results)
    score = _ratio(grounded, len(results))
    return GroundednessScore(
        score=score,
        hallucination_rate=round(1 - score, 4) if results else 0.0,
        grounded=grounded,
        total=len(results),
        failing=[r for r in results if not r.grounded],
    )


def citation_validity(
    report: Report,
    llm: BaseChatModel | None = None,
    *,
    check_url: Callable[[str], UrlCheck] = url_exists,
    config: RunnableConfig | None = None,
) -> CitationValidityScore:
    """Share of citations whose URL exists and whose source supports the claim (0-1).

    Raises:
        CitationMetricsError: The judge's verdicts are malformed or incomplete.
    """
    return _validity(report, _judge_report(report, llm, config), check_url)


def groundedness(
    report: Report, llm: BaseChatModel | None = None, *, config: RunnableConfig | None = None
) -> GroundednessScore:
    """Share of claims fully backed by the passages they cite (0-1), and the hallucination rate.

    Raises:
        CitationMetricsError: The judge's verdicts are malformed or incomplete.
    """
    return _groundedness(_judge_report(report, llm, config))


def citation_metrics(
    report: Report,
    llm: BaseChatModel | None = None,
    *,
    check_url: Callable[[str], UrlCheck] = url_exists,
    config: RunnableConfig | None = None,
) -> CitationMetrics:
    """Citation validity and groundedness from one judge pass over the report."""
    rows = _judge_report(report, llm, config)
    return CitationMetrics(
        topic=report.topic,
        citation_validity=_validity(report, rows, check_url),
        groundedness=_groundedness(rows),
    )
