"""GET /evaluation (api/evaluation.py) and the comparison report the eval runner writes."""

import csv

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.evaluation import install_evaluation
from eval.run import COLUMNS, write_comparison_report


def write_results(path, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({"status": "ok", "error": "", **row})


@pytest.fixture
def results(tmp_path):
    return tmp_path


@pytest.fixture
def client(results):
    app = FastAPI()
    install_evaluation(app, results)
    return TestClient(app)


def test_empty_folder_is_not_an_error(client):
    body = client.get("/evaluation").json()
    assert [v["name"] for v in body["versions"]] == ["with-verify", "without-verify"]
    assert all(v["topics"] == [] for v in body["versions"])
    assert body["comparison"] is None and body["report_markdown"] is None


def test_one_version_has_topics_and_means_but_no_comparison(client, results):
    write_results(
        results / "with-verify.csv",
        [
            {"topic_id": "t1", "topic": "A", "groundedness": "0.8", "coverage": "0.5"},
            {"topic_id": "t2", "topic": "B", "groundedness": "0.6"},
            {"topic_id": "t3", "topic": "C", "status": "error", "error": "503", "groundedness": "0.1"},
        ],
    )
    body = client.get("/evaluation").json()
    with_verify, without = body["versions"]
    assert [t["topic_id"] for t in with_verify["topics"]] == ["t1", "t2", "t3"]
    assert with_verify["topics"][2]["status"] == "error"
    assert with_verify["means"]["groundedness"] == pytest.approx(0.7)  # the failed topic is left out
    assert with_verify["means"]["coverage"] == pytest.approx(0.5)
    assert without["topics"] == [] and body["comparison"] is None


def test_last_row_of_a_topic_counts(client, results):
    write_results(
        results / "with-verify.csv",
        [
            {"topic_id": "t1", "status": "error", "error": "429"},
            {"topic_id": "t1", "groundedness": "0.9"},
        ],
    )
    topic = client.get("/evaluation").json()["versions"][0]["topics"][0]
    assert topic["status"] == "ok" and topic["metrics"]["groundedness"] == 0.9


def test_both_versions_give_a_comparison(client, results):
    write_results(results / "with-verify.csv", [{"topic_id": "t1", "groundedness": "0.9"}])
    write_results(results / "without-verify.csv", [{"topic_id": "t1", "groundedness": "0.6"}])
    comparison = client.get("/evaluation").json()["comparison"]
    row = next(m for m in comparison["metrics"] if m["name"] == "groundedness")
    assert comparison["topics"] == ["t1"]
    assert row["winner"] == "a" and row["delta"] == pytest.approx(0.3)


def test_unreadable_file_is_treated_as_missing(client, results):
    (results / "with-verify.csv").write_bytes(b"\xff\xfe\x00bad")
    assert client.get("/evaluation").json()["versions"][0]["topics"] == []


def test_comparison_report_is_written_when_both_versions_exist(results):
    assert write_comparison_report(results) is None  # nothing to compare yet
    write_results(results / "with-verify.csv", [{"topic_id": "t1", "groundedness": "0.9"}])
    assert write_comparison_report(results) is None  # one version only
    write_results(results / "without-verify.csv", [{"topic_id": "t1", "groundedness": "0.6"}])
    report = write_comparison_report(results)
    assert report == results / "comparison.md"
    assert "Groundedness" in report.read_text(encoding="utf-8")


def test_report_is_served_to_the_page(client, results):
    write_results(results / "with-verify.csv", [{"topic_id": "t1", "groundedness": "0.9"}])
    write_results(results / "without-verify.csv", [{"topic_id": "t1", "groundedness": "0.6"}])
    write_comparison_report(results)
    assert "Groundedness" in client.get("/evaluation").json()["report_markdown"]
