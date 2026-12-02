"""System versions to compare (T045): the research graph with and without verify.

    from eval.versions import research_graph

    graph = research_graph("without-verify")          # version B
    result = run_research(case["topic"], graph=graph)

Brief, Module 4: compare at least two versions of the system, e.g. "with/without a
verification step". The versions differ only in their research graph:

* **with-verify** (version A): the system as it ships. Verify (T014) checks every
  drafted claim against its cited sources and keeps only supported claims; the verify
  loop (T015) gives rejected claims one rewrite.
* **without-verify** (version B): the verify node is replaced by `skip_verify`, which
  marks drafted sections verified unchanged. No claim is checked or dropped and no
  verdict is recorded, so the verify loop never runs either. Everything else (planner,
  search, reader, writer and their prompts and models) is the same.

The eval runner (T044, `python -m eval.run --version <name>`) builds each version's
graph with `research_graph(name)`; `eval.compare` then compares the two results files.
"""

from collections.abc import Callable, Mapping
from typing import Any

from agents.research.state import ResearchState
from core.models import SectionStatus

WITH_VERIFY = "with-verify"
WITHOUT_VERIFY = "without-verify"


def skip_verify(state: ResearchState) -> dict[str, Any]:
    """Version B's verify step: drafted sections become verified unchanged (no LLM call).

    A status-only change, like the real verify on claims it keeps, so `version` is not
    bumped and no `verification` entry is written (the verify loop sees nothing to redo).
    """
    passed = {
        sid: section.model_copy(update={"status": SectionStatus.VERIFIED})
        for sid, section in state["sections"].items()
        if section.status == SectionStatus.DRAFTED
    }
    return {"sections": passed} if passed else {}


# Node overrides per version, on top of the research graph's defaults.
VERSIONS: dict[str, Mapping[str, Callable[..., dict[str, Any]]]] = {
    WITH_VERIFY: {},
    WITHOUT_VERIFY: {"verify": skip_verify},
}

DESCRIPTIONS: dict[str, str] = {
    WITH_VERIFY: "verify checks every claim against its sources; unsupported claims get one rewrite, then are dropped",
    WITHOUT_VERIFY: "drafted claims go into the report unchecked",
}


def research_nodes(version: str, overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The node overrides for `version`, plus `overrides` (e.g. offline nodes in tests).

    Raises:
        ValueError: Unknown version.
    """
    if version not in VERSIONS:
        raise ValueError(f"unknown version {version!r}; expected one of {sorted(VERSIONS)}")
    return {**(overrides or {}), **VERSIONS[version]}


def research_graph(version: str, overrides: Mapping[str, Any] | None = None, **build_kwargs: Any):
    """The compiled research graph for `version` (`build_research_graph` keyword arguments
    such as `checkpointer=` pass through). The version's own nodes win over `overrides`."""
    from agents.research.graph import build_research_graph

    return build_research_graph(research_nodes(version, overrides), **build_kwargs)
