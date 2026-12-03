"""eval/run.py: every test topic, every metric, one results CSV (T044). Offline.

The research graph runs on the offline nodes of the version-comparison tests; one fake
LLM plays every judge and the chatbot; RAGAS is a fake `evaluate_fn`; the knowledge base
is a temporary Chroma with keyword embeddings; system metrics are scripted.
"""

import csv
import re

import pytest
from langchain_core.runnables import RunnableLambda

from core.config import ConfigError, Settings
from eval import compare as cmp
from eval import run as runner
from eval.chatbot_metrics import ReferenceJudgement
from eval.citation_metrics import ClaimJudgement, PassageVerdict, SectionJudgement
from eval.report_metrics import AspectVerdict, CoverageJudgement, StructureJudgement
from eval.system_metrics import RunMetrics
from eval.versions import WITH_VERIFY, WITHOUT_VERIFY
from kb.answer import AnswerDraft
from tests.test_compare_versions import BAD, VerifyLLM, offline_nodes
from tests.test_store import KeywordEmbeddings

CASE = {
    "id": "topic_01",
    "topic": "EVs in India",
    "expected_aspects": ["Market size", "Policy", "Charging"],
    "chat_qa": {"answerable": ["What happened in the market?"], "unanswerable": ["Any bread recipe?"]},
}


class JudgeLLM:
    """Every judge and the chatbot, answering by schema: claims with BAD are unsupported,
    the first two aspects are covered, the chatbot cites the first passage."""

    def __init__(self, fail_on=None):
        self.fail_on = fail_on
        self.calls: list[str] = []

    def with_structured_output(self, schema):
        def run(messages, *args, **kwargs):
            prompt = messages[1].content
            self.calls.append(schema.__name__)
            if schema is self.fail_on:
                raise RuntimeError("judge down")
            if schema is SectionJudgement:
                claims = re.findall(r'<claim number="(\d+)" cites="([^"]*)">(.*?)</claim>', prompt)
                return SectionJudgement(claims=[
                    ClaimJudgement(
                        claim_number=int(n),
                        passages=[PassageVerdict(source_id=s, supports=BAD not in t, reason="r") for s in c.split(", ")],
                        grounded=BAD not in t,
                        reason="r",
                    )
                    for n, c, t in claims
                ])
            if schema is CoverageJudgement:
                count = len(re.findall(r"^\d+\. ", prompt.split("<aspects>")[1], re.M))
                return CoverageJudgement(
                    verdicts=[AspectVerdict(aspect_number=i, covered=i <= 2, reason="r") for i in range(1, count + 1)]
                )
            if schema is StructureJudgement:
                return StructureJudgement(clarity=4, organization=4, flow=4, rationale="ok")
            if schema is ReferenceJudgement:
                return ReferenceJudgement(covered=True, answer="The market grew.")
            if schema is AnswerDraft:
                pid = re.search(r'<passage id="(C\d+)"', prompt).group(1)
                return AnswerDraft(found=True, paragraphs=[f"The market grew [{pid}]."])
            raise AssertionError(schema)

        return RunnableLambda(run)


def fake_ragas(samples, names, **kwargs):
    return [{name: 0.8 for name in names} for _ in samples]


SYSTEM = RunMetrics(run_id="r1", thread_id="t", module="research", latency_s=12.5, total_tokens=900,
                    prompt_tokens=700, completion_tokens=200, cost_usd=None, llm_calls=6, tool_calls=4, search_calls=2)


@pytest.fixture
def hooks(tmp_path):
    from chromadb.api.client import SharedSystemClient

    from kb.store import get_chroma_client

    llm = JudgeLLM()
    yield {
        "overrides": offline_nodes(VerifyLLM()),
        "llm": llm,
        "embeddings": KeywordEmbeddings(),
        "client": get_chroma_client(path=tmp_path / "chroma"),
        "check_url": lambda url: pytest.fail("every cited page was read; no URL check expected"),
        "system_fn": lambda thread_id: SYSTEM,
        "evaluate_fn": fake_ragas,
        "run_config": object(),  # RAGAS isn't needed with a fake evaluate_fn
    }
    SharedSystemClient.clear_system_cache()


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# ------------------------------------------------------------------------ one topic


def test_one_topic_gets_every_metric(hooks):
    row = runner.run_topic(CASE, WITH_VERIFY, **hooks)

    assert row["status"] == "ok" and row["topic_id"] == "topic_01" and row["version"] == WITH_VERIFY
    assert re.fullmatch(r"eval-with-verify-topic_01-[0-9a-f]{8}", row["thread_id"])
    assert row["sections"] == 2 and row["sources"] == 2
    # Report quality: verify dropped the BAD claims, so everything left is grounded.
    assert row["groundedness"] == 1.0 and row["hallucination_rate"] == 0.0 and row["citation_validity"] == 1.0
    assert row["coverage"] == pytest.approx(2 / 3) and row["structure"] == 4.0
    assert row["source_diversity"] == 0.0  # both cited sources are on news.test
    # Chatbot: answered the covered question, declined the bread one.
    assert row["faithfulness"] == 0.8 and row["context_recall"] == 0.8
    assert row["correct_refusal_rate"] == 1.0 and row["false_refusal_rate"] == 0.0 and row["chat_errors"] == 0
    # System, from the (scripted) LangSmith run.
    assert row["latency_s"] == 12.5 and row["total_tokens"] == 900.0 and row["cost_usd"] is None


def test_without_verify_keeps_unsupported_claims(hooks):
    row = runner.run_topic(CASE, WITHOUT_VERIFY, **hooks)

    assert row["status"] == "ok" and row["groundedness"] == 0.5 and row["hallucination_rate"] == 0.5
    assert "VerifyJudgement" not in hooks["llm"].calls


def test_a_failing_topic_keeps_the_metrics_so_far(hooks):
    hooks["llm"] = JudgeLLM(fail_on=StructureJudgement)

    row = runner.run_topic(CASE, WITH_VERIFY, **hooks)

    assert row["status"] == "error" and row["error"] == "RuntimeError: judge down"
    assert row["groundedness"] == 1.0  # computed before the failure
    assert "coverage" not in row and "faithfulness" not in row


def test_config_error_stops_the_run(hooks):
    def no_key(thread_id):
        raise ConfigError("LANGSMITH_API_KEY is not set")

    hooks["system_fn"] = no_key
    with pytest.raises(ConfigError):
        runner.run_topic(CASE, WITH_VERIFY, **hooks)


def test_no_system_metrics_leaves_those_columns_blank(hooks):
    hooks["system_fn"] = lambda thread_id: None

    row = runner.run_topic(CASE, WITH_VERIFY, **hooks)

    assert row["status"] == "ok" and not any(c in row for c in runner.SYSTEM_COLUMNS)


# ------------------------------------------------------------------- all topics, CSV


def test_run_eval_writes_one_row_per_topic_that_compare_reads(hooks, tmp_path):
    second = {**CASE, "id": "topic_02", "topic": "Solar in Kenya"}
    out = tmp_path / "results" / "with-verify.csv"
    lines = []

    rows = runner.run_eval([CASE, second], WITH_VERIFY, out, echo=lines.append, **hooks)

    assert [r["topic_id"] for r in rows] == ["topic_01", "topic_02"]
    saved = read_rows(out)
    assert list(saved[0]) == runner.COLUMNS and [r["topic_id"] for r in saved] == ["topic_01", "topic_02"]
    assert saved[0]["cost_usd"] == "" and saved[0]["groundedness"] == "1.0"
    assert lines[0] == "[1/2] topic_01: EVs in India" and "groundedness 1.00" in lines[1]

    results = cmp.load_results(out, extra_metrics=["faithfulness"])
    assert results["topic_02"]["groundedness"] == 1.0 and results["topic_02"]["faithfulness"] == 0.8
    assert results["topic_01"]["latency_s"] == 12.5


def test_a_failed_topic_does_not_stop_the_others(hooks, tmp_path):
    def planner(state):
        if "fail" in state["topic"]:
            raise RuntimeError("planner down")
        return offline_nodes(VerifyLLM())["planner"](state)

    hooks["overrides"] = {**hooks["overrides"], "planner": planner}
    out = tmp_path / "out.csv"

    rows = runner.run_eval([{**CASE, "id": "bad", "topic": "please fail"}, CASE], WITH_VERIFY, out,
                           echo=lambda line: None, **hooks)

    assert [r["status"] for r in rows] == ["error", "ok"]
    saved = read_rows(out)
    assert saved[0]["status"] == "error" and "planner down" in saved[0]["error"] and saved[0]["groundedness"] == ""
    assert saved[1]["status"] == "ok"


def test_rows_are_appended_and_the_last_one_counts(hooks, tmp_path):
    out = tmp_path / "out.csv"
    runner.append_row(out, {"topic_id": "topic_01", "status": "error", "error": "x"})
    runner.run_eval([CASE], WITH_VERIFY, out, echo=lambda line: None, **hooks)

    assert [r["status"] for r in read_rows(out)] == ["error", "ok"]
    assert cmp.load_results(out)["topic_01"]["groundedness"] == 1.0


def test_refuses_a_file_with_other_columns(tmp_path):
    out = tmp_path / "other.csv"
    out.write_text("a,b\n1,2\n", encoding="utf-8")

    with pytest.raises(ValueError, match="other columns"):
        runner.append_row(out, {"topic_id": "t"})


def test_unknown_version_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="unknown version"):
        runner.run_eval([CASE], "v9", tmp_path / "x.csv")


def test_the_real_test_set_loads():
    cases = runner.load_test_set()
    assert len(cases) >= 12 and all({"id", "topic", "expected_aspects", "chat_qa"} <= set(c) for c in cases)


# ----------------------------------------------------------------------- system metrics


def traced(*runs):
    calls = []

    def fetch(thread_id, settings):
        calls.append(thread_id)
        return list(runs[min(len(calls), len(runs)) - 1])

    return fetch, calls


ON = Settings(_env_file=None, langsmith_tracing=True, langsmith_api_key="k")


def test_system_metrics_need_tracing():
    fetch, calls = traced([SYSTEM])

    assert runner.langsmith_system_metrics("t", settings=Settings(_env_file=None), fetch=fetch) is None
    assert calls == []


def test_system_metrics_wait_for_the_finished_research_run():
    running = SYSTEM.model_copy(update={"latency_s": None})
    chat = SYSTEM.model_copy(update={"module": "chat", "run_id": "c"})
    fetch, calls = traced([], [running, chat], [SYSTEM, chat])
    waits = []

    m = runner.langsmith_system_metrics("t", settings=ON, fetch=fetch, sleep=waits.append, wait_s=1.0)

    assert m == SYSTEM and len(calls) == 3 and waits == [1.0, 1.0]


def test_system_metrics_give_up_with_what_langsmith_has():
    running = SYSTEM.model_copy(update={"latency_s": None})
    fetch, calls = traced([running])

    m = runner.langsmith_system_metrics("t", settings=ON, fetch=fetch, sleep=lambda s: None, attempts=3)

    assert m == running and len(calls) == 3


def test_resumed_runs_are_added_up():
    resumed = SYSTEM.model_copy(update={"run_id": "r2", "latency_s": 7.5, "total_tokens": 100, "cost_usd": 0.01})
    fetch, _ = traced([SYSTEM, resumed])

    m = runner.langsmith_system_metrics("t", settings=ON, fetch=fetch)

    assert m.latency_s == 20.0 and m.total_tokens == 1000 and m.llm_calls == 12
    assert m.cost_usd is None  # one run had no price


# ------------------------------------------------------------------------- command line


def test_main_runs_the_test_set_into_the_version_csv(monkeypatch, tmp_path):
    seen = {}

    def fake_run_eval(cases, version, out):
        seen.update(cases=len(cases), version=version, out=out)
        return [{"topic_id": "topic_01", "status": "ok"}]

    monkeypatch.setattr(runner, "_require_ragas", lambda: None)
    monkeypatch.setattr(runner, "run_eval", fake_run_eval)
    monkeypatch.setattr(runner, "RESULTS_DIR", tmp_path)

    assert runner.main(["--version", "without-verify"]) == 0
    assert seen == {"cases": len(runner.load_test_set()), "version": "without-verify",
                    "out": tmp_path / "without-verify.csv"}


def test_main_exit_code_reports_failed_topics(monkeypatch, capsys):
    monkeypatch.setattr(runner, "_require_ragas", lambda: None)
    monkeypatch.setattr(runner, "run_eval", lambda *a: [{"topic_id": "t1", "status": "error"}])

    assert runner.main([]) == 1
    assert "failed: t1" in capsys.readouterr().err


def test_main_stops_before_any_topic_without_ragas(monkeypatch, capsys):
    monkeypatch.setattr(runner.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(runner, "run_eval", lambda *a: pytest.fail("no topic should run"))

    assert runner.main([]) == 1
    assert "uv sync --group eval" in capsys.readouterr().err
