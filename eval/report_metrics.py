"""Report quality metrics: coverage, source diversity, structure & readability (T041).

    import json
    from eval.report_metrics import report_metrics

    case = json.load(open("eval/test_set.json"))["topics"][0]
    m = report_metrics(report, case["expected_aspects"])
    m.coverage.score, m.diversity.score, m.structure.overall

- Coverage: an LLM judge decides, per expected aspect from the test set, whether the
  report covers it; score = covered / total (0-1).
- Source diversity: computed, no LLM. Looks at the domains of the cited sources; score
  is their normalized Shannon entropy (0 = all from one site, 1 = every source from a
  different site). Reports where one domain supplies more than DOMAIN_SHARE_LIMIT (40%)
  of the cited sources are flagged `over_concentrated`.
- Structure & readability: an LLM judge scores clarity, organization and flow 1-5
  against the rubric in `prompts/structure_judge.md`; overall = their mean.

The judges use `core.llm.get_llm(temperature=0)` unless an `llm` is passed in. Bad judge
output raises `ReportMetricsError`.
"""

import math
from collections import Counter
from collections.abc import Sequence
from functools import lru_cache

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field, ValidationError

from core.config import PROJECT_ROOT
from core.models import Report

PROMPTS_DIR = PROJECT_ROOT / "prompts"

DOMAIN_SHARE_LIMIT = 0.4  # flag reports where one domain supplies more than this share of cited sources


class ReportMetricsError(Exception):
    """An LLM judge did not return a usable verdict."""


# --- judge output schemas (what the LLM fills in) ---------------------------------


class AspectVerdict(BaseModel):
    """Verdict for one expected aspect."""

    aspect_number: int = Field(description="Number of the aspect in the given list (1-based).")
    covered: bool = Field(description="True if the report says something concrete about this aspect.")
    reason: str = Field(description="One sentence pointing to what the report says, or that it says nothing.")


class CoverageJudgement(BaseModel):
    """Coverage verdicts, one per expected aspect."""

    verdicts: list[AspectVerdict]


class StructureJudgement(BaseModel):
    """Rubric scores for structure and readability."""

    clarity: int = Field(ge=1, le=5, description="1-5: are sentences clear and precise?")
    organization: int = Field(ge=1, le=5, description="1-5: are sections logical, distinct and well ordered?")
    flow: int = Field(ge=1, le=5, description="1-5: does the report read as a connected whole?")
    rationale: str = Field(description="Two or three sentences on the main strengths and weaknesses.")


# --- results -----------------------------------------------------------------------


class AspectResult(BaseModel):
    aspect: str
    covered: bool
    reason: str = ""


class CoverageScore(BaseModel):
    score: float = Field(description="Covered aspects / expected aspects, 0-1.")
    covered: int
    total: int
    aspects: list[AspectResult]


class DiversityScore(BaseModel):
    score: float = Field(description="Normalized Shannon entropy of cited-source domains, 0-1.")
    cited_sources: int
    unique_domains: int
    top_domain: str | None = None
    top_domain_share: float = Field(default=0.0, description="Share of cited sources from the top domain, 0-1.")
    over_concentrated: bool = Field(
        default=False, description=f"True if one domain supplies more than {DOMAIN_SHARE_LIMIT:.0%} of cited sources."
    )
    domains: dict[str, int] = Field(default_factory=dict, description="Cited sources per domain.")


class StructureScore(BaseModel):
    clarity: int
    organization: int
    flow: int
    overall: float = Field(description="Mean of clarity, organization and flow, 1-5.")
    rationale: str = ""


class ReportMetrics(BaseModel):
    topic: str
    coverage: CoverageScore
    diversity: DiversityScore
    structure: StructureScore


# --- helpers -----------------------------------------------------------------------


@lru_cache
def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").strip()


def render_report(report: Report) -> str:
    """Plain-text report for the judges: title, section headings and claim text."""
    parts = [f"# {report.topic}"]
    for section in report.sections:
        body = " ".join(claim.text for claim in section.claims) or "(no content)"
        parts.append(f"## {section.title}\n{body}")
    return "\n\n".join(parts)


def _judge(llm: BaseChatModel | None, schema: type[BaseModel], prompt: str, content: str,
           config: RunnableConfig | None) -> BaseModel:
    from core.llm import get_llm  # here so importing this module needs no API key

    llm = llm or get_llm(temperature=0)
    messages = [SystemMessage(load_prompt(prompt)), HumanMessage(content)]
    try:
        result = llm.with_structured_output(schema).invoke(messages, config=config)
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise ReportMetricsError(f"{prompt}: LLM returned no structured verdict")
        return result if isinstance(result, schema) else schema.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise ReportMetricsError(f"{prompt}: LLM returned a malformed verdict: {exc}") from exc


# --- metrics -----------------------------------------------------------------------


def coverage(report: Report, expected_aspects: Sequence[str], llm: BaseChatModel | None = None,
             *, config: RunnableConfig | None = None) -> CoverageScore:
    """LLM judge: which of `expected_aspects` does the report cover?

    Raises:
        ValueError: No expected aspects given.
        ReportMetricsError: The judge's verdicts are malformed, or miss, repeat or invent
            an aspect number.
    """
    aspects = [a.strip() for a in expected_aspects if a and a.strip()]
    if not aspects:
        raise ValueError("expected_aspects must not be empty")

    numbered = "\n".join(f"{i}. {a}" for i, a in enumerate(aspects, start=1))
    content = f"<report>\n{render_report(report)}\n</report>\n\n<aspects>\n{numbered}\n</aspects>"
    judgement = _judge(llm, CoverageJudgement, "coverage_judge", content, config)

    numbers = [v.aspect_number for v in judgement.verdicts]
    duplicates = sorted({n for n in numbers if numbers.count(n) > 1})
    if duplicates:
        raise ReportMetricsError(f"coverage_judge: more than one verdict for aspect(s) {duplicates}")
    unknown = sorted(n for n in numbers if not 1 <= n <= len(aspects))
    if unknown:
        raise ReportMetricsError(f"coverage_judge: verdicts for unknown aspect number(s) {unknown}")
    by_number = {v.aspect_number: v for v in judgement.verdicts}
    missing = [i for i in range(1, len(aspects) + 1) if i not in by_number]
    if missing:
        raise ReportMetricsError(f"coverage_judge: no verdict for aspect(s) {missing}")

    results = [
        AspectResult(aspect=a, covered=by_number[i].covered, reason=by_number[i].reason)
        for i, a in enumerate(aspects, start=1)
    ]
    covered = sum(r.covered for r in results)
    return CoverageScore(score=covered / len(results), covered=covered, total=len(results), aspects=results)


def source_diversity(report: Report) -> DiversityScore:
    """How spread out the cited sources are across websites (no LLM).

    Score is the Shannon entropy of the domain distribution divided by its maximum
    (log of the number of cited sources): 1 when every source is from a different
    domain, 0 when they all come from one (or there are fewer than two sources).
    `over_concentrated` is set when the top domain's share exceeds DOMAIN_SHARE_LIMIT.
    """
    domains = Counter(source.domain for source in report.references())
    n = sum(domains.values())
    if n == 0:
        return DiversityScore(score=0.0, cited_sources=0, unique_domains=0)

    entropy = -sum((c / n) * math.log(c / n) for c in domains.values())
    score = entropy / math.log(n) if n > 1 else 0.0
    top_domain, top_count = domains.most_common(1)[0]
    return DiversityScore(
        score=round(score, 4),
        cited_sources=n,
        unique_domains=len(domains),
        top_domain=top_domain,
        top_domain_share=round(top_count / n, 4),
        over_concentrated=top_count / n > DOMAIN_SHARE_LIMIT,
        domains=dict(domains.most_common()),
    )


def structure(report: Report, llm: BaseChatModel | None = None,
              *, config: RunnableConfig | None = None) -> StructureScore:
    """LLM judge: clarity, organization and flow (1-5 each) against the rubric.

    Raises:
        ReportMetricsError: The judge's scores are malformed or out of range.
    """
    content = f"<report>\n{render_report(report)}\n</report>"
    j = _judge(llm, StructureJudgement, "structure_judge", content, config)
    return StructureScore(
        clarity=j.clarity, organization=j.organization, flow=j.flow,
        overall=round((j.clarity + j.organization + j.flow) / 3, 2), rationale=j.rationale,
    )


def report_metrics(report: Report, expected_aspects: Sequence[str], llm: BaseChatModel | None = None,
                   *, config: RunnableConfig | None = None) -> ReportMetrics:
    """Coverage, source diversity and structure for one report (one judge LLM for both judges)."""
    from core.llm import get_llm

    llm = llm or get_llm(temperature=0)
    return ReportMetrics(
        topic=report.topic,
        coverage=coverage(report, expected_aspects, llm, config=config),
        diversity=source_diversity(report),
        structure=structure(report, llm, config=config),
    )
