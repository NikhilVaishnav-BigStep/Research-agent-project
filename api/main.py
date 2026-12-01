"""FastAPI app for ResearchPilot: start a research run, approve its outline, poll it.

Run it locally (one worker, default 127.0.0.1 bind):

    uv run uvicorn api.main:app --reload

    curl -i -X POST localhost:8000/research -H 'content-type: application/json' \\
         -d '{"topic": "EV two-wheelers in India"}'           # 202, awaiting_approval + outline
    curl -i -X POST localhost:8000/research/<thread_id>/outline \\
         -H 'content-type: application/json' -d '{"decision": "approve"}'   # 202, running
    curl localhost:8000/research/<thread_id>                  # status + report

Runs pause after the planner until the outline is approved or edited (T017). They are
stored in the SQLite checkpoint file (`CHECKPOINT_DB`), so a paused run survives a
restart; a run that was executing when the server stopped shows as `failed`.
Use a single worker. There is no authentication yet (plan D3): keep it on localhost.

In tests, build the app with injected runs instead of the module-level `app`:

    from api.main import create_app
    from api.runs import ResearchRuns

    client = TestClient(create_app(ResearchRuns.in_memory(nodes={"planner": stubs.planner})))
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from agents.research.approval import OutlineDecision
from agents.research.planner import PlannerError
from api.runs import (
    ProviderError,
    ResearchRuns,
    RunConflictError,
    RunNotFoundError,
    TooManyRunsError,
)
from api.schemas import DecisionResponse, ResearchRequest, RunResponse, StartResponse
from core.config import ConfigError

PLANNER_ERROR = "The planner could not produce a usable outline. Try again or rephrase the topic."
PROVIDER_ERROR = "The LLM provider failed or is unavailable. Try again later."
TOO_MANY_RUNS = "Too many research runs in progress. Try again later."
NOT_FOUND = "research run not found"


def create_app(runs: ResearchRuns | None = None) -> FastAPI:
    """Build the API around `runs`, or open SQLite-backed runs at startup when none is given.

    POST routes are sync `def`, so blocking LLM calls run in FastAPI's threadpool. GET and
    /health are `async`: they only read state, so polling never waits on that pool.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Opened here, not at import, so importing api.main touches no settings or files.
        owned = None
        if runs is None:
            owned = app.state.runs = ResearchRuns.from_settings()
        try:
            yield
        finally:
            if owned is not None:
                owned.close()

    app = FastAPI(title="ResearchPilot API", lifespan=lifespan)
    if runs is not None:
        app.state.runs = runs

    def get_runs(request: Request) -> ResearchRuns:
        return request.app.state.runs

    def error(status_code: int, detail: str) -> JSONResponse:
        return JSONResponse(status_code=status_code, content={"detail": detail})

    @app.exception_handler(PlannerError)
    async def _planner_error(request: Request, exc: PlannerError) -> JSONResponse:
        # Fixed text: the exception can quote the topic and malformed LLM output.
        return error(502, PLANNER_ERROR)

    @app.exception_handler(ProviderError)
    async def _provider_error(request: Request, exc: ProviderError) -> JSONResponse:
        return error(502, PROVIDER_ERROR)

    @app.exception_handler(ConfigError)
    async def _config_error(request: Request, exc: ConfigError) -> JSONResponse:
        # Safe to return: it names the missing env var, never a value.
        return error(503, str(exc))

    @app.exception_handler(TooManyRunsError)
    async def _too_many_runs(request: Request, exc: TooManyRunsError) -> JSONResponse:
        return error(429, TOO_MANY_RUNS)

    @app.exception_handler(RunNotFoundError)
    async def _not_found(request: Request, exc: RunNotFoundError) -> JSONResponse:
        return error(404, NOT_FOUND)

    @app.exception_handler(RunConflictError)
    async def _conflict(request: Request, exc: RunConflictError) -> JSONResponse:
        return error(409, str(exc))  # our own fixed messages

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/research", status_code=202, response_model=StartResponse)
    def start_research(body: ResearchRequest, request: Request, response: Response) -> StartResponse:
        """Plan the report and pause: the outline waits for approval (T017)."""
        thread_id, outline = get_runs(request).start(body.topic)
        response.headers["Location"] = f"/research/{thread_id}"
        return StartResponse(thread_id=thread_id, status="awaiting_approval", outline=outline)

    @app.post("/research/{thread_id}/outline", status_code=202, response_model=DecisionResponse)
    def decide_outline(
        thread_id: str,
        decision: OutlineDecision,
        request: Request,
        response: Response,
        background_tasks: BackgroundTasks,
    ) -> DecisionResponse:
        """Approve the outline (`{"decision": "approve"}`) or replace it
        (`{"decision": "edit", "sections": [...]}`); the run then finishes in the background."""
        runs = get_runs(request)
        runs.decide(thread_id, decision)
        background_tasks.add_task(runs.resume, thread_id, decision)
        response.headers["Location"] = f"/research/{thread_id}"
        return DecisionResponse(thread_id=thread_id, status="running")

    @app.get("/research/{thread_id}", response_model=RunResponse)
    async def get_research(thread_id: str, request: Request) -> RunResponse:
        """Status, outline and report of one run."""
        run = get_runs(request).get(thread_id)
        if run is None:
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        return run

    return app


app = create_app()
