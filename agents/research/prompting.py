"""Helpers for putting untrusted text (page text, titles, claims) into tagged LLM prompts.

Used by the writer (T010) and verify (T014) nodes. Only `<` and `>` are escaped (plus
`"` in attributes): escaping `&` or `'` would show the model entities (`&amp;`) it
might copy into its answer. See agents/research/writer.py for the full rationale.
"""


def one_line(text: str) -> str:
    """Collapse whitespace so a field can't start a new `title:`-style line in the prompt."""
    return " ".join(text.split())


def escape_text(text: str) -> str:
    """Escape untrusted text so it can't open or close a prompt tag."""
    return text.replace("<", "&lt;").replace(">", "&gt;")


def escape_attr(text: str) -> str:
    """Like `escape_text`, plus `"` so the text can't end a quoted attribute."""
    return escape_text(text).replace('"', "&quot;")
