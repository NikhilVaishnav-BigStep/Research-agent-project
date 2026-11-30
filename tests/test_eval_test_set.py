import json
from pathlib import Path

import pytest

TEST_SET = Path(__file__).resolve().parent.parent / "eval" / "test_set.json"
TOPICS = json.loads(TEST_SET.read_text(encoding="utf-8"))["topics"]


def test_has_12_topics_with_unique_ids_and_names():
    assert len(TOPICS) == 12
    assert len({t["id"] for t in TOPICS}) == 12
    assert len({t["topic"].lower() for t in TOPICS}) == 12


@pytest.mark.parametrize("topic", TOPICS, ids=lambda t: t["id"])
def test_topic_has_aspects_and_questions(topic):
    assert topic["topic"].strip() and topic["domain"].strip()
    aspects = topic["expected_aspects"]
    assert len(aspects) >= 5
    assert len(set(aspects)) == len(aspects)

    qa = topic["chat_qa"]
    assert len(qa["answerable"]) == 5
    assert len(qa["unanswerable"]) == 2
    questions = qa["answerable"] + qa["unanswerable"]
    assert len(set(questions)) == len(questions)
    assert all(q.strip().endswith("?") for q in questions)
