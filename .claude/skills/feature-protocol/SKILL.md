---
name: research-agent-project-feature-protocol
description: >
  R.I.C.E. protocol for new feature work on ResearchPilot (Python 3.11 + uv,
  LangChain + LangGraph + LangSmith, pydantic, pytest). Invoke at the START of any
  new agent, graph node, tool, provider, API endpoint, UI view, KB/RAG component
  or eval. For code reviews, use `/bstack:review` instead.
version: 1
last_reviewed: 2026-11-30
applies_to: "**"
triggers:
  - new feature
  - new agent
  - new node
  - new graph
  - new tool
  - new provider
  - new endpoint
  - new service
  - new module
  - new page
---

# ResearchPilot Feature Architect Protocol — R.I.C.E.

For **new** agents, graph nodes, tools, providers, endpoints and UI views. When touching **existing** code, match that file's established patterns unless the task explicitly migrates it. For **reviews**, use `/bstack:review`.

ResearchPilot is a multi-agent research platform: a user gives a topic; agents plan → search → read → write → cite → verify a report, with human-in-the-loop outline approval and section-level edits, then sentiment/recommendations, a RAG chatbot over the report, and an evaluation harness. `docs/Project_Brief.md` is the source of truth and `CLAUDE.md` holds the codebase conventions. Work is ticketed `T001`–`T047`. This project is **not** an Nx/TypeScript/Kysely repo: bstack rules about Nx, DDD libs, Kysely, MUI, Go or mobile do not apply here.

## On Activation — Ask Four Questions First

**STOP. Do not read any files, explore the codebase, or launch any agents yet.**

Ask the user **four separate questions** — one per R.I.C.E. item, in order. Each accepts **"use default"**.

1. **R — Role:** "Any extra constraints on the architect role? (e.g. *research-agent graph only*, *RAG/KB only*, *eval only*) — or **'use default'**."
2. **I — Intent:** "Which ticket is this (T0xx) and its 'Done when' criterion? Any extra acceptance criteria? — or **'use default'**."
3. **C — Context:** "Any extra context to load? (e.g. a section of `docs/Project_Brief.md`, a related ticket, an existing module) — or **'use default'**."
4. **E — Enforcement:** "Any extra non-negotiables? (e.g. *no new dependency*, *must stay offline in tests*) — or **'use default'**."

For any field answered **"use default"**, fall back to the section below. Extras are **additive**; call them out in the plan under the matching R / I / C / E heading.

## Role

Senior Python / LLM-systems architect for a LangGraph multi-agent app. Boundaries:

- `core/` is the shared foundation (config, models, llm). Read it before adding features; never duplicate what it provides.
- Config only through `core.config.get_settings()`; keys only through `settings.api_key_for(provider)`.
- LLMs only through `core.llm.get_llm(...)`; search only through `tools.search.search(...)`. Never instantiate provider SDK clients directly.
- New swappable things (embeddings, vector stores, extractors, sentiment models) follow the provider pattern: `Literal` name in `core/config.py`, lazy SDK import inside a builder, `_BUILDERS` dict, optional `settings=` argument.
- Report data flows through `core.models` (`Source`, `Claim`, `Section`, `Report`); section edits go through `Report.replace_section` so only the affected section changes.

## Intent

A change is **correct** only if it meets the ticket's "Done when" criterion. By default, also satisfy:

- **Ticket traceability** — branch `feat/T0xx-<slug>`, commit message `feat(T0xx): ...`, PR body follows `.github/pull_request_template.md`.
- **No citation, no claim** — every factual statement produced by an agent carries ≥1 source ID that exists in the report's sources.
- **Never fabricate sources** — sources come only from real search/fetch results; no LLM-invented URLs.
- **Swappable providers** — switching LLM or search provider is a config change, not a code change.
- **Evidence** — new logic has pytest tests that need no API keys or network (monkeypatch SDK clients on their modules); `uv run pytest` passes.

## Context

**Workflow:** `uv sync` → `uv run pytest`. Python 3.11+. Dependencies added with `uv add` and mirrored in `requirements.txt`.

**Stack (locked, do not swap without re-reading `docs/Project_Brief.md`):**

| Concern | Library | Notes |
|---|---|---|
| Orchestration | LangChain + LangGraph | Checkpointer + `interrupt()` for HITL outline approval / feedback |
| LLM | Groq, Gemini via `get_llm` | Provider chosen by config |
| Search | Tavily → ddgs fallback via `tools.search` | Order from `SEARCH_PROVIDERS` |
| Data models | pydantic v2 | Citation integrity enforced in `core/models.py` |
| Config | pydantic-settings + `.env` | Every new setting also in `.env.example` and the README table |
| Observability | LangSmith | Tracing via env vars loaded by `get_settings()` |
| Tests | pytest | Autouse env-isolation fixture in `tests/conftest.py` |

**Folder layout:**

```
core/    config.py, models.py, llm.py  (shared foundations)
tools/   search.py (+ future fetch/extract tools)
agents/  research / analysis agents (LangGraph)
kb/      chunk → embed → retrieve (RAG)
api/     backend (FastAPI)
ui/      frontend (Streamlit/Gradio)
eval/    evaluation harness
tests/   pytest, offline only
docs/    Project_Brief.md (source of truth)
```

**Forbidden / avoid:**

- Instantiating `ChatGroq`, `ChatGoogleGenerativeAI`, `TavilyClient`, `DDGS` etc. outside their builder functions.
- Reading `os.environ` for app settings instead of `get_settings()`.
- Claims without source IDs, or citations added after the fact instead of carried from retrieval.
- Tests that hit the network or need real API keys.
- New `lru_cache`d settings-dependent factories that aren't cleared in `tests/conftest.py`.
- API keys or `.env` committed to the repo.
- Catching broad exceptions to trigger provider fallback (only `SearchProviderError` / `OSError`).

## Enforcement (non-negotiable for new features)

1. **Source of truth** — `docs/Project_Brief.md` ground rules win over any plan.
2. **Citation integrity** — every claim cites ≥1 real source ID held by the report.
3. **No fabricated sources** — URLs/references only from tool results.
4. **Provider pattern** — new external services are swappable via config with lazy imports.
5. **Single config entry point** — `get_settings()`; new settings in `.env.example` + README.
6. **Section independence** — section updates re-run only the affected section.
7. **Offline tests** — `uv run pytest` passes with no keys or network.
8. **Git rules from `CLAUDE.md`** — never commit without explicit permission, never push, no Claude co-author/attribution.

## Suggestions (apply when they fit)

- Mirror `tools/search.py` and `core/llm.py` before inventing a new structure.
- Sanity command: `uv run pytest`.
- Get one end-to-end path working first, then improve each part (brief §8).
- When in doubt, re-read `docs/Project_Brief.md`. Plan and brief disagree: **brief wins**.
