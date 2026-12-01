"""Reader node: fetch each found source and store its main text on the Source.

For every source ID listed in `state["section_sources"]` whose `Source.content`
is still empty, the node fetches the page and extracts its main text
(`tools.fetch.read_page`, trafilatura), trims it to MAX_CONTENT_CHARS and returns
the updated `Source` under the same ID. The text therefore stays attached to its
source ID from the start, which is what the writer cites.

* Pages are read in parallel (MAX_WORKERS threads); results do not depend on the
  order they finish in. The threads come from LangChain's `ContextThreadPoolExecutor`,
  which copies the caller's context into each worker, so page reads stay inside the
  run's callbacks and LangSmith trace (T043 system metrics count them as tool calls).
* A page that cannot be read (`FetchError`: HTTP error, timeout, PDF or other
  non-HTML, no readable text, non-public host) is logged to `errors` and keeps
  empty `content`; the writer must not use it for claims. Running the node again
  retries only sources that still have no content.
* `errors` is an append-only log, so a page that fails and later succeeds keeps
  its old error entry. Whether a source is usable is decided by `Source.content`
  (non-empty = read), never by `errors`.
* Sources not listed under any section are ignored, and sources that already
  have content are never fetched again.
* `Source.retrieved_at` is set to when the page text was downloaded. With the disk
  cache (T016) that can be days before this run, and the reference list must show it.
  A `read_fn` returning a plain `str` leaves `retrieved_at` unchanged.
"""

import logging
from collections.abc import Callable
from typing import Any

# Copies the caller's context into each worker thread, so page reads made there stay in
# the run's callbacks / LangSmith trace (a plain ThreadPoolExecutor would drop them).
from langchain_core.runnables.config import ContextThreadPoolExecutor

from agents.research.state import ErrorRecord, ResearchState
from core.models import Source
from tools import fetch as fetch_tool
from tools.fetch import FetchError, PageText

logger = logging.getLogger(__name__)

NODE_NAME = "reader"
MAX_CONTENT_CHARS = 6000  # per source; keeps a section's sources within an LLM prompt
MAX_WORKERS = 8

# Returns the page text, or a PageText to also record when it was downloaded.
ReadFn = Callable[[str], "str | PageText"]


def trim(text: str, limit: int = MAX_CONTENT_CHARS) -> str:
    """Cut `text` to at most `limit` characters, at a paragraph, sentence or word
    boundary when one is reasonably close."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in ("\n", ". ", " "):
        index = cut.rfind(sep)
        if index >= limit // 2:
            return cut[: index + (1 if sep == ". " else 0)].rstrip()
    return cut


def _read_page(url: str) -> PageText:
    """Default reader: fetch + extract (or the disk cache), with the download time.
    Looked up at call time so tests can replace it."""
    return fetch_tool.read_page_entry(url)


def sources_to_read(state: ResearchState) -> list[str]:
    """IDs of sources listed under a section that have no content yet, in
    first-listed order, without duplicates."""
    sources = state.get("sources") or {}
    wanted: dict[str, None] = {}
    for entry in (state.get("section_sources") or {}).values():
        for source_id in entry.source_ids:
            source = sources.get(source_id)
            if source is not None and not source.content:
                wanted.setdefault(source_id)
    return list(wanted)


def make_reader_node(
    read_fn: ReadFn | None = None,
    *,
    max_chars: int = MAX_CONTENT_CHARS,
    max_workers: int = MAX_WORKERS,
):
    """Reader node using `read_fn(url) -> text` (default: `tools.fetch.read_page`)."""
    if max_chars < 1 or max_workers < 1:
        raise ValueError("max_chars and max_workers must be at least 1")

    def reader(state: ResearchState) -> dict[str, Any]:
        source_ids = sources_to_read(state)
        if not source_ids:
            return {}
        sources = state["sources"]
        run = read_fn or _read_page

        def read(source: Source) -> str | PageText | FetchError:
            try:
                return run(str(source.url))
            except FetchError as exc:
                return exc

        with ContextThreadPoolExecutor(max_workers=min(max_workers, len(source_ids))) as pool:
            # A list, not a generator: ContextThreadPoolExecutor.map needs len().
            outcomes = list(pool.map(read, [sources[sid] for sid in source_ids]))

        updated: dict[str, Source] = {}
        errors: list[ErrorRecord] = []
        for source_id, outcome in zip(source_ids, outcomes):
            fetched_at = outcome.fetched_at if isinstance(outcome, PageText) else None
            raw = outcome.text if isinstance(outcome, PageText) else outcome
            text = "" if isinstance(outcome, FetchError) else trim(raw, max_chars)
            if not text:
                reason = outcome if isinstance(outcome, FetchError) else "no readable text on the page"
                logger.info("Could not read %s (%s): %s", source_id, sources[source_id].url, reason)
                errors.append(ErrorRecord(node=NODE_NAME, message=f"[{source_id}] {reason}"))
                continue
            changes: dict[str, Any] = {"content": text}
            if fetched_at is not None:
                changes["retrieved_at"] = fetched_at
            updated[source_id] = sources[source_id].model_copy(update=changes)

        update: dict[str, Any] = {}
        if updated:
            update["sources"] = updated
            update["version"] = 1  # source text is report content
        if errors:
            update["errors"] = errors
        return update

    return reader


reader = make_reader_node()
