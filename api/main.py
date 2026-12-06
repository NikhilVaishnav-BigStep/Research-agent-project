"""FastAPI app for ResearchPilot: start a research run, approve its outline, poll it.

Run it locally (one worker, default 127.0.0.1 bind), then open http://127.0.0.1:8000 for
the web frontend (ui/, served by api/web.py):

    uv run uvicorn api.main:app --reload

    curl -i -X POST localhost:8000/research -H 'content-type: application/json' \\
         -d '{"topic": "EV two-wheelers in India"}'           # 202, awaiting_approval + outline
    curl -i -X POST localhost:8000/research/<thread_id>/outline \\
         -H 'content-type: application/json' -d '{"decision": "approve"}'   # 202, running
    curl localhost:8000/research/<thread_id>                  # status + report
    curl -X POST localhost:8000/research/<thread_id>/feedback \\
         -H 'content-type: application/json' -d '{"instruction": "Make section 2 more detailed"}'
    curl -X POST localhost:8000/analysis/<thread_id>          # sentiment + recommendations
    curl localhost:8000/analysis/<thread_id>                  # the stored analysis (+ stale)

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
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Request, Response

from agents.research.approval import OutlineDecision
from api.analysis import ReportAnalyses
from api.errors import (
    ANALYSE_ERRORS,
    ANALYSIS_GET_ERRORS,
    CHAT_ERRORS,
    DECIDE_ERRORS,
    FEEDBACK_ERRORS,
    GET_ERRORS,
    INGEST_ERRORS,
    START_ERRORS,
    install_error_handlers,
)
from api.evaluation import RESULTS_DIR, install_evaluation
from api.kb import ReportKnowledgeBase
from api.runs import ResearchRuns, RunNotFoundError
from api.web import install_web
from api.schemas import (
    AnalysisResponse,
    ChatRequest,
    ChatResponse,
    DecisionResponse,
    FeedbackRequest,
    FeedbackResponse,
    IngestResponse,
    ResearchRequest,
    RunResponse,
    StartResponse,
)


def create_app(
    runs: ResearchRuns | None = None,
    kb: ReportKnowledgeBase | None = None,
    analyses: ReportAnalyses | None = None,
    results_dir: Path | None = None,
) -> FastAPI:
    """Build the API around `runs`, `kb` and `analyses`, or open SQLite-backed ones at
    startup when not given. `results_dir` is where the Evaluation page reads the eval
    runner's CSV files from (default: eval/results/).

    POST routes are sync `def`, so blocking LLM calls run in FastAPI's threadpool. GET and
    /health are `async`: they only read state, so polling never waits on that pool.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Opened here, not at import, so importing api.main touches no settings or files.
        owned_runs = owned_kb = owned_analyses = None
        if runs is None:
            owned_runs = app.state.runs = ResearchRuns.from_settings()
        if kb is None:
            owned_kb = app.state.kb = ReportKnowledgeBase.from_settings(app.state.runs)
        if analyses is None:
            owned_analyses = app.state.analyses = ReportAnalyses.from_settings(app.state.runs)
        try:
            yield
        finally:
            if owned_analyses is not None:
                owned_analyses.close()
            if owned_kb is not None:
                owned_kb.close()
            if owned_runs is not None:
                owned_runs.close()

    app = FastAPI(title="ResearchPilot API", lifespan=lifespan)
    if runs is not None:
        app.state.runs = runs
    if kb is not None:
        app.state.kb = kb
    if analyses is not None:
        app.state.analyses = analyses

    install_error_handlers(app)  # one error body for every error (api/errors.py)

    def get_runs(request: Request) -> ResearchRuns:
        return request.app.state.runs

    def get_kb(request: Request) -> ReportKnowledgeBase:
        return request.app.state.kb

    def get_analyses(request: Request) -> ReportAnalyses:
        return request.app.state.analyses

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/research", status_code=202, response_model=StartResponse, responses=START_ERRORS
    )
    def start_research(body: ResearchRequest, request: Request, response: Response) -> StartResponse:
        """Plan the report and pause: the outline waits for approval (T017)."""
        thread_id, outline = get_runs(request).start(body.topic)
        response.headers["Location"] = f"/research/{thread_id}"
        return StartResponse(thread_id=thread_id, status="awaiting_approval", outline=outline)

    @app.post(
        "/research/{thread_id}/outline",
        status_code=202,
        response_model=DecisionResponse,
        responses=DECIDE_ERRORS,
    )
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

    @app.post(
        "/research/{thread_id}/feedback",
        response_model=FeedbackResponse,
        responses=FEEDBACK_ERRORS,
    )
    def give_feedback(thread_id: str, body: FeedbackRequest, request: Request) -> FeedbackResponse:
        """Apply a change request to the completed report ("Make section 3 more detailed",
        "Replace the weak sources in section 2") and return the updated run. Only the
        affected sections are re-researched; the request waits until they are done."""
        run, change = get_runs(request).feedback(thread_id, body.instruction, body.section_id)
        return FeedbackResponse(thread_id=thread_id, change=change, run=run)

    @app.get("/research/{thread_id}", response_model=RunResponse, responses=GET_ERRORS)
    async def get_research(thread_id: str, request: Request) -> RunResponse:
        """Status, outline and report of one run."""
        run = get_runs(request).get(thread_id)
        if run is None:
            raise RunNotFoundError(thread_id)
        return run

    @app.post("/kb/{thread_id}/ingest", response_model=IngestResponse, responses=INGEST_ERRORS)
    def ingest_report(thread_id: str, request: Request) -> IngestResponse:
        """Put the completed run's verified report into the knowledge base (T036).
        Run it again to replace the earlier version."""
        return get_kb(request).ingest(thread_id)

    @app.post("/chat/{thread_id}", response_model=ChatResponse, responses=CHAT_ERRORS)
    def chat_with_report(thread_id: str, body: ChatRequest, request: Request) -> ChatResponse:
        """Ask about the run's ingested report. Omit `session_id` to start a conversation;
        send the returned one with follow-up questions."""
        reply = get_kb(request).chat(thread_id, body.question, body.session_id)
        answer = reply.answer
        return ChatResponse(
            session_id=reply.session_id,
            question=reply.question,
            standalone_question=reply.standalone_question,
            status=answer.status,
            answer=answer.text,
            citations=answer.citations,
            reason=answer.reason,
        )

    @app.post("/analysis/{thread_id}", response_model=AnalysisResponse, responses=ANALYSE_ERRORS)
    def analyse_report(thread_id: str, request: Request) -> AnalysisResponse:
        """Analyse the completed run's verified report (T030): per-section and overall
        sentiment, per-source sentiment and recommendations. Waits until done; run it
        again to replace the earlier analysis (e.g. after feedback)."""
        return get_analyses(request).analyse(thread_id)

    @app.get("/analysis/{thread_id}", response_model=AnalysisResponse, responses=ANALYSIS_GET_ERRORS)
    def get_analysis(thread_id: str, request: Request) -> AnalysisResponse:  # blocking SQLite reads: threadpool
        """The run's stored analysis; `stale` is true if the report changed since."""
        return get_analyses(request).get(thread_id)

    install_evaluation(app, results_dir or RESULTS_DIR)  # read-only view of eval/results/ for the Evaluation page
    install_web(app, get_runs)  # report view, Markdown download and the frontend under /app/
    return app


app = create_app()
