import pytest

import classifier
import poller

GOOD = '{"importance": "low", "reason": "routine"}'
NO_RATING = "I need more information to rate this."


class Model:
    """Stands in for Bedrock: answers by title, and raises when the answer is an exception."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def converse(self, messages, **_):
        prompt = messages[0]["content"][0]["text"]
        title = next(t for t in self.answers if f"Title: {t}\n" in prompt)
        self.asked.append(title)
        answer = self.answers[title]
        if isinstance(answer, Exception):
            raise answer
        return {"output": {"message": {"content": [{"text": answer}]}}, "usage": {"inputTokens": 1, "outputTokens": 1}}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(classifier, "MIN_INTERVAL", 0)


def add(db, title, summary="text"):
    return poller._store_entries(db, [{"id": title, "source": "s", "platform": "github", "title": title, "url": "https://example.com",
                         "published": "2026-12-01T00:00:00+00:00", "summary": summary, "tags": ""}])


def test_an_item_the_model_never_rates_is_given_up_after_two_runs(db):
    # Two, because the RatingFailing alarm needs three failed hourly runs in a row: one odd item must not set it off.
    add(db, "odd")
    model = Model({"odd": NO_RATING})
    runs = [classifier.rate_pending(db, client=model) for _ in range(4)]
    assert model.asked == ["odd", "odd"]
    assert [r["failed"] for r in runs] == [1, 1, 0, 0]
    assert [r.get("pending", 0) for r in runs] == [1, 0, 0, 0]


def test_an_outage_never_uses_up_an_items_tries(db):
    add(db, "fine")
    for _ in range(5):
        assert classifier.rate_pending(db, client=Model({"fine": ConnectionError("down")}))["failed"] == 1
    assert classifier.rate_pending(db, client=Model({"fine": GOOD}))["rated"] == 1


def test_an_edited_item_gets_new_tries(db):
    add(db, "odd")
    for _ in range(3):
        classifier.rate_pending(db, client=Model({"odd": NO_RATING}))
    add(db, "odd", summary="the vendor wrote more")
    assert classifier.rate_pending(db, client=Model({"odd": GOOD}))["rated"] == 1


def test_a_bad_answer_is_logged_with_the_item_and_what_the_model_said(db):
    add(db, "odd")
    stats = classifier.rate_pending(db, client=Model({"odd": NO_RATING}))
    assert stats["last_bad_answer"] == {"id": "odd", "answer": NO_RATING}
