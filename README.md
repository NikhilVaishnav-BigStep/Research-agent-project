# ResearchPilot

A multi-agent research and insights platform: give it a topic and it plans, searches, reads and writes a cited research report, then lets you steer it, analyse it and chat with it. See [docs/Project_Brief.md](docs/Project_Brief.md) for the full brief.

## Project layout

| Folder    | Purpose                                                               |
|-----------|-----------------------------------------------------------------------|
| `core/`   | Shared building blocks: config loader, data models, LLM factory       |
| `agents/` | LangGraph agents (research/report agent, analysis agent)              |
| `tools/`  | Agent tools: web search, page fetching, content extraction            |
| `kb/`     | Knowledge base: chunking, embeddings, vector store, RAG chatbot       |
| `api/`    | Backend API                                                           |
| `ui/`     | User interface                                                        |
| `eval/`   | Evaluation: test topics, metrics, version comparison                  |
| `tests/`  | Unit tests                                                            |
| `docs/`   | Project documentation                                                 |

## Setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync            # create .venv and install dependencies from uv.lock
uv run pytest      # run the tests
```

Without uv: `python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`.

## Environment variables

Copy `.env.example` to `.env` and fill in your keys. Settings are loaded by `core.config.get_settings()`; real environment variables take precedence over `.env`.

| Variable            | Default                   | Description                                  |
|---------------------|---------------------------|----------------------------------------------|
| `LLM_PROVIDER`      | `groq`                    | Default chat model provider: `groq` or `gemini` |
| `LLM_TEMPERATURE`   | `0`                       | Sampling temperature (0–2)                   |
| `GROQ_API_KEY`      | –                         | Required when using Groq                     |
| `GROQ_MODEL`        | `llama-3.3-70b-versatile` | Groq model name                              |
| `GOOGLE_API_KEY`    | –                         | Required when using Gemini                   |
| `GEMINI_MODEL`      | `gemini-2.5-flash`        | Gemini model name                            |
| `LANGSMITH_TRACING` | `false`                   | Enable LangSmith tracing                     |
| `LANGSMITH_API_KEY` | –                         | Required when tracing is enabled             |
| `LANGSMITH_PROJECT` | `research-pilot`          | LangSmith project name                       |

## Using the LLM

Always get chat models from the factory so the provider can be swapped through config:

```python
from core.llm import get_llm

llm = get_llm()                      # provider/model from .env
llm = get_llm("gemini")              # or pick a provider explicitly
```

## Contributing

- `main` is protected: work on a branch and open a pull request.
- Add dependencies with `uv add <package>` (or `uv add --dev <package>`), then mirror them in `requirements.txt`.
- Never commit secrets. `.env` is git-ignored.
