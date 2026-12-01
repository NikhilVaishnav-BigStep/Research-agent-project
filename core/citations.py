"""Inline citation markers: the one parser for `[S1]` / `[S1, S3]` in claim text.

    from core.citations import find_citations, rewrite_citations

    find_citations("Sales grew [S1, S3]. Prices fell [S2].")      # ["S1", "S3", "S2"]
    rewrite_citations("Sales grew [S1, S3].", lambda ids: [i for i in ids if i != "S3"])
    # "Sales grew [S1]."

The writer (T010) puts markers in claim text, the Markdown renderer (T011) renumbers
them, and verify (T014) removes the ones a source does not support. They all go
through this module so a marker means the same thing everywhere.

An ID inside a marker is either one of the `ids` passed in (matched literally, so any
ID format works) or a generic ID: the search node's short `S<n>` or core's
`src_<hex>`. Generic IDs are recognised even when not passed, so a marker citing an
ID the caller did not expect is still found (and can be removed).
"""

import re
from collections.abc import Callable, Iterable

# Marker ids recognised even when the caller does not list them.
GENERIC_ID = r"S\d+|src_[0-9a-f]+"


def marker_pattern(ids: Iterable[str] | None = None) -> re.Pattern[str]:
    """`[ID]` / `[ID, ID]` markers; group 1 holds the comma-separated IDs."""
    alternatives = [re.escape(i) for i in sorted(set(ids or ()), key=len, reverse=True) if i]
    token = "(?:" + "|".join([*alternatives, GENERIC_ID]) + ")"
    return re.compile(rf"\[\s*({token}(?:\s*,\s*{token})*)\s*\]")


def _split(group: str) -> list[str]:
    return [i.strip() for i in group.split(",")]


def find_citations(text: str, ids: Iterable[str] | None = None) -> list[str]:
    """IDs cited by markers in `text`, de-duplicated, in order of first appearance."""
    found = (i for m in marker_pattern(ids).finditer(text) for i in _split(m.group(1)))
    return list(dict.fromkeys(found))


def rewrite_citations(
    text: str,
    replace: Callable[[list[str]], list[str]],
    ids: Iterable[str] | None = None,
) -> str:
    """Replace every marker's IDs with `replace(ids)` (order kept, duplicates removed).

    An empty result removes the marker. The whitespace a removed marker leaves is
    collapsed and any space before `.,;:` is dropped, so "grew [S9]." becomes "grew.".
    """

    def sub(match: re.Match[str]) -> str:
        kept = list(dict.fromkeys(replace(_split(match.group(1)))))
        return f"[{', '.join(kept)}]" if kept else ""

    rewritten = " ".join(marker_pattern(ids).sub(sub, text).split())
    return re.sub(r"\s+([.,;:])", r"\1", rewritten)


def strip_citations(text: str, ids: Iterable[str] | None = None) -> str:
    """`text` with every marker removed (e.g. to show or embed a claim without them)."""
    return rewrite_citations(text, lambda _: [], ids)
