"""FastAPI app for ResearchPilot: start a research run and poll it.

Run it locally (one worker, default 127.0.0.1 bind):

    uv run uvicorn api.main:app --reload

    curl -i -X POST localhost:8000/research -H 'content-type: application/json' \\
         -d '{"topic": "EV two-wheelers in India"}'       # 202, thread_id + outline
    curl localhost:8000/research/<thread_id>              # status + report

Runs are kept in memory (plan D4): use a single worker, and runs are lost on restart.
There is no authentication yet (plan D3): keep it on localhost, never expose it publicly.

In tests, build the app with injected runs instead of the module-level `app`:

    from api.main import create_app
    from api.runs import ResearchRuns

    client = TestClient(create_app(ResearchRuns.in_memory(nodes={"planner": stubs.planner})))
"""

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from agents.research.planner import PlannerError
from api.runs import ResearchRuns, TooManyRunsError
from api.schemas import ResearchRequest, RunResponse, StartResponse
from core.config import ConfigError

PLANNER_ERROR = "The planner could not produce a usable outline. Try again or rephrase the topic."
TOO_MANY_RUNS = "Too many research runs in progress. Try again later."


def create_app(runs: ResearchRuns | None = None) -> FastAPI:
    """Build the API around `runs` (default: in-memory runs with the real graph).

    POST is a sync `def`, so the blocking planner/LLM call runs in FastAPI's threadpool.
    GET and /health are `async`: they only read memory, so polling never waits for a
    threadpool thread that a long run is holding.
    """
    if runs is None:
        runs = ResearchRuns.in_memory()
    app = FastAPI(title="ResearchPilot API")

    @app.exception_handler(PlannerError)
    async def _planner_error(request: Request, exc: PlannerError) -> JSONResponse:
        # Fixed text: the exception can quote the topic and malformed LLM output.
        return JSONResponse(status_code=502, content={"detail": PLANNER_ERROR})

    @app.exception_handler(ConfigError)
    async def _config_error(request: Request, exc: ConfigError) -> JSONResponse:
        # Safe to return: it names the missing env var, never a value.
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(TooManyRunsError)
    async def _too_many_runs(request: Request, exc: TooManyRunsError) -> JSONResponse:
        return JSONResponse(status_code=429, content={"detail": TOO_MANY_RUNS})

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/research", status_code=202, response_model=StartResponse)
    def start_research(
        body: ResearchRequest, response: Response, background_tasks: BackgroundTasks
    ) -> StartResponse:
        """Plan the report, return the outline, and finish the run in the background."""
        thread_id, outline = runs.start(body.topic)
        response.headers["Location"] = f"/research/{thread_id}"
        background_tasks.add_task(runs.resume, thread_id)
        return StartResponse(thread_id=thread_id, status="running", outline=outline)

    @app.get("/research/{thread_id}", response_model=RunResponse)
    async def get_research(thread_id: str) -> RunResponse:
        """Status, outline and report of one run."""
        run = runs.get(thread_id)
        if run is None:
            raise HTTPException(status_code=404, detail="research run not found")
        return run

    return app


app = create_app()
