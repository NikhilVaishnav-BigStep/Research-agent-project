"""Chat model factory.

The provider is chosen by configuration, not code, so the LLM can be swapped
(Gemini, Groq, Ollama, Anthropic, ...) when a free tier runs out. Set
``RESEARCH_LLM_MODEL`` to a ``provider:model`` string understood by
``langchain.chat_models.init_chat_model`` and install that provider's
LangChain integration package, e.g.::

    RESEARCH_LLM_MODEL=google_genai:gemini-2.5-flash   # langchain-google-genai
    RESEARCH_LLM_MODEL=groq:llama-3.3-70b-versatile    # langchain-groq
    RESEARCH_LLM_MODEL=ollama:qwen3:8b                 # langchain-ollama
"""

from __future__ import annotations

import os

from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel


def get_model_id() -> str:
    model_id = os.getenv("RESEARCH_LLM_MODEL", "").strip()
    if not model_id:
        raise RuntimeError(
            "RESEARCH_LLM_MODEL is not set. Use a 'provider:model' string, "
            "e.g. 'google_genai:gemini-2.5-flash' (see .env.example)."
        )
    return model_id


def get_chat_model(model_id: str | None = None, **kwargs) -> BaseChatModel:
    """Build the configured chat model. Extra kwargs go to the provider."""
    kwargs.setdefault("temperature", 0)
    return init_chat_model(model_id or get_model_id(), **kwargs)
