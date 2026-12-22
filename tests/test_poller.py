import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import poller
import store

SAMPLES = Path(__file__).parent / "samples"
RSS = (SAMPLES / "rss.xml").read_text()
ATOM = (SAMPLES / "atom.xml").read_text()


def source(url, id_="example", **extra):
    return {"id": id_, "name": "Example", "platform": "example", "category": "test", "url": url,
            "site": "https://example.com/", **extra}


def page(*lines):
    return "<html><body>" + "".join(f"<p>{line}</p>" for line in lines) + "</body></html>"


LONG = "This paragraph is here so that the page has enough text to count as a real page. " * 5


def changes(db):
    return [dict(r) for r in db.execute("SELECT * FROM changes ORDER BY id")]


def streak(db, id_="example"):
    return db.execute("SELECT fail_streak FROM feeds WHERE source=?", (id_,)).fetchone()[0]


# ---- reading feeds

def test_rss_entry_is_read_with_its_date_in_utc():
    entry = poller.parse(RSS.encode(), source("x"))[0]
    assert entry == {"id": "example:post-1", "source": "example", "platform": "example", "title": "Old API is deprecated",
                     "url": "https://example.com/old-api", "published": "2026-11-02T08:00:00+00:00",
                     "summary": "The old API stops on 1 March.", "tags": "deprecation"}


def test_entry_without_a_title_is_skipped():
    assert [e["id"] for e in poller.parse(RSS.encode(), source("x"))] == ["example:post-1", "example:post-3"]


def test_entry_without_a_date_gets_the_time_we_saw_it():
    seen = datetime.fromisoformat(poller.parse(RSS.encode(), source("x"))[1]["published"])
    assert abs(datetime.now(timezone.utc) - seen) < timedelta(seconds=10)


def test_atom_entry_uses_the_public_link():
    assert poller.parse(ATOM.encode(), source("x"))[0]["url"] == "https://example.com/v2"


def test_atom_entry_keeps_its_published_date_when_updated_comes_first():
    assert poller.parse(ATOM.encode(), source("x"))[0]["published"] == "2026-11-01T09:00:00+00:00"


def test_xml_entities_are_refused(vendor, db):
    vendor.serve('<!DOCTYPE rss [<!ENTITY a "boom">]>' + RSS.split("?>", 1)[1].replace("No date here", "&a;"))
    status, new, _ = poller.poll(source(vendor.url), db)
    assert (status, new) == ("error: EntitiesForbidden", 0)


# ---- polling a feed

def test_polling_twice_stores_an_entry_once(vendor, db):
    vendor.serve(RSS)
    assert poller.poll(source(vendor.url), db) == ("ok", 2, 0)
    assert poller.poll(source(vendor.url), db) == ("ok", 0, 0)
    assert len(changes(db)) == 2


def test_edited_entry_is_marked_and_loses_its_rating(vendor, db):
    vendor.serve(RSS)
    poller.poll(source(vendor.url), db)
    db.execute("UPDATE changes SET ai_importance='low'")
    vendor.serve(RSS.replace("1 March", "1 April"))
    assert poller.poll(source(vendor.url), db) == ("ok", 0, 1)
    edited, untouched = changes(db)
    assert "1 April" in edited["summary"]
    assert (edited["revision"], edited["ai_importance"]) == (1, None)
    assert edited["updated_at"] is not None
    assert edited["published"] == "2026-11-02T08:00:00+00:00"
    assert (untouched["revision"], untouched["ai_importance"]) == (0, "low")


def test_unchanged_feed_answers_not_modified(vendor, db):
    vendor.serve(RSS, etag='"v1"')
    poller.poll(source(vendor.url), db)
    assert poller.poll(source(vendor.url), db)[0] == "not-modified"
    assert streak(db) == 0


@pytest.mark.parametrize("body, http, expected", [
    ("", 500, "http-500"),
    ("<rss><channel></channel></rss>", 200, "empty-feed"),
    ("<rss><channel>", 200, "error: ParseError"),
])
def test_bad_answers_count_as_failures_until_a_good_one(vendor, db, body, http, expected):
    vendor.serve(body, status=http)
    assert poller.poll(source(vendor.url), db)[0] == expected
    poller.poll(source(vendor.url), db)
    assert streak(db) == 2
    vendor.serve(RSS)
    poller.poll(source(vendor.url), db)
    assert streak(db) == 0


@pytest.mark.parametrize("broken", ["<rss><channel>", "<rss><channel></channel></rss>"])
def test_broken_feed_with_an_etag_does_not_turn_healthy(vendor, db, broken):
    vendor.serve(broken, etag='"broken"')
    poller.poll(source(vendor.url), db)
    assert poller.poll(source(vendor.url), db)[0] not in poller.HEALTHY
    assert streak(db) == 2


def test_nearly_empty_page_with_an_etag_does_not_turn_healthy(vendor, db):
    vendor.serve(page("Loading"), etag='"broken"')
    watched = source(vendor.url, kind="page")
    poller.poll(watched, db)
    assert poller.poll(watched, db)[0] == "empty-feed"
    assert streak(db) == 2


@pytest.mark.parametrize("kind", ["feed", "page"])
def test_huge_answer_is_refused(vendor, db, monkeypatch, kind):
    monkeypatch.setattr(poller, "MAX_BYTES", 5_000)
    vendor.serve(RSS + " " * 5_000)
    assert poller.poll(source(vendor.url, kind=kind), db)[0] == "error: TooLarge"
    assert changes(db) == []


def test_one_broken_source_does_not_stop_the_others(vendor, db, monkeypatch):
    vendor.serve(RSS)
    monkeypatch.setattr(store, "SOURCES", [source("http://127.0.0.1:1/", "down"), source(vendor.url, "up")])
    results, total, rating = poller.run()
    assert [(r["source"], r["new"], r["streak"]) for r in results] == [("down", 0, 1), ("up", 2, 0)]
    assert (total, rating) == (2, None)


def test_source_polled_recently_is_left_alone(vendor, db):
    vendor.serve(RSS)
    slow = source(vendor.url, min_interval_hours=6)
    poller.poll(slow, db)
    assert poller.poll(slow, db) == ("skipped", 0, 0)


# ---- watching a page that has no feed

def test_first_visit_to_a_page_reports_nothing(vendor, db):
    vendor.serve(page(LONG))
    assert poller.poll(source(vendor.url, kind="page"), db) == ("baseline", 0, 0)
    assert changes(db) == []


def test_changed_page_reports_what_was_added_and_removed(vendor, db):
    watched = source(vendor.url, kind="page", tags=["policy"])
    vendor.serve(page(LONG, "Apps may use the old payment method."))
    poller.poll(watched, db)
    vendor.serve(page(LONG, "Apps must use the new payment method."))
    assert poller.poll(watched, db) == ("changed", 1, 0)
    (change,) = changes(db)
    assert change["summary"] == ("Added: Apps must use the new payment method. "
                                 "Removed: Apps may use the old payment method.")
    assert "policy" in change["tags"].split(",")


def test_tiny_page_change_is_ignored(vendor, db):
    watched = source(vendor.url, kind="page")
    vendor.serve(page(LONG, "Updated 1 May"))
    poller.poll(watched, db)
    vendor.serve(page(LONG, "Updated 2 May"))
    assert poller.poll(watched, db) == ("ok", 0, 0)


def test_scripts_and_menus_are_not_page_text():
    markup = "<nav>Menu</nav><script>var x = 1</script><p>Rule  one</p><p>1234567890123</p>"
    assert poller.extract_text(markup) == ["Rule one"]


# ---- found in review, 2026-12-20

MONDAY = "Mon, 02 Nov 2026 10:00:00 GMT"


def backdate(db, hours):
    past = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    db.execute("UPDATE feeds SET last_polled=?", (past,))
    db.commit()


@pytest.mark.parametrize("kind", ["feed", "page"])
def test_answer_cut_off_on_the_way_is_a_failure(vendor, db, kind):
    watched = source(vendor.url, kind=kind)
    body = page(LONG, *(f"Rule number {i} of the policy." for i in range(40))) if kind == "page" else RSS
    vendor.serve(body)
    poller.poll(watched, db)
    before = changes(db)
    vendor.serve(body, etag='"b"', cut=True)
    assert poller.poll(watched, db) == ("error: IncompleteRead", 0, 0)
    assert changes(db) == before


def test_validators_saved_by_the_old_version_are_dropped_once(vendor, db):
    """The old version could save a broken answer's ETag and then call the source healthy for ever."""
    db.execute("INSERT INTO feeds(source,etag,last_modified,last_status) VALUES('example','\"broken\"',?,'not-modified')", (MONDAY,))
    db.execute("PRAGMA user_version = 0")
    db.commit()
    vendor.serve("<rss><channel></channel></rss>", etag='"broken"', modified=MONDAY)
    upgraded = store.connect()
    assert poller.poll(source(vendor.url), upgraded)[0] == "empty-feed"
    vendor.serve(RSS, etag='"good"')
    poller.poll(source(vendor.url), upgraded)
    upgraded.close()
    again = store.connect()
    assert poller.poll(source(vendor.url), again)[0] == "not-modified"
    again.close()


def test_failing_page_is_tried_every_poll_until_it_recovers(vendor, db):
    slow = source(vendor.url, kind="page", min_interval_hours=6)
    vendor.serve("", status=500)
    assert [poller.poll(slow, db)[0] for _ in range(3)] == ["http-500"] * 3
    assert streak(db) == 3
    vendor.serve(page(LONG))
    assert poller.poll(slow, db)[0] == "baseline"
    assert poller.poll(slow, db)[0] == "skipped"


def test_slow_source_is_polled_again_after_its_interval(vendor, db):
    vendor.serve(RSS)
    slow = source(vendor.url, min_interval_hours=6)
    poller.poll(slow, db)
    backdate(db, 7)
    assert poller.poll(slow, db)[0] == "ok"


def test_last_modified_is_used_after_a_good_answer_only(vendor, db):
    vendor.serve("<rss><channel></channel></rss>", modified=MONDAY)
    poller.poll(source(vendor.url), db)
    assert poller.poll(source(vendor.url), db)[0] == "empty-feed"
    vendor.serve(RSS, modified=MONDAY)
    poller.poll(source(vendor.url), db)
    assert poller.poll(source(vendor.url), db)[0] == "not-modified"


def test_entry_stored_before_hashes_existed_is_not_called_an_edit(vendor, db):
    vendor.serve(RSS)
    poller.poll(source(vendor.url), db)
    db.execute("UPDATE changes SET content_hash=NULL")
    assert poller.poll(source(vendor.url), db) == ("ok", 0, 0)
    assert all(c["content_hash"] and not c["revision"] for c in changes(db))


def test_edited_entry_gets_new_tags(vendor, db):
    vendor.serve(RSS)
    poller.poll(source(vendor.url), db)
    vendor.serve(RSS.replace("Old API is deprecated", "Old API pricing"))
    poller.poll(source(vendor.url), db)
    assert changes(db)[0]["tags"] == "pricing"


def test_page_change_is_reported_once(vendor, db):
    watched = source(vendor.url, kind="page")
    vendor.serve(page(LONG))
    poller.poll(watched, db)
    vendor.serve(page(LONG, "A whole new rule about something important."))
    assert poller.poll(watched, db)[0] == "changed"
    assert poller.poll(watched, db)[0] == "ok"


def test_alarm_figures_come_from_the_poll(vendor, db, monkeypatch, capsys):
    class Context:
        def get_remaining_time_in_millis(self):
            return 900_000

    vendor.serve(RSS)
    monkeypatch.setattr(store, "SOURCES", [source("http://127.0.0.1:1/", "down"), source(vendor.url, "up")])
    for _ in range(5):
        answer = poller.handler({"rate_limit": 0}, Context())
    assert answer == {"total": 2, "failed": 1, "max_fail_streak": 5, "stale": []}
    answer = poller.handler({"rate_limit": 0}, Context())
    assert answer == {"total": 2, "failed": 1, "max_fail_streak": 6, "stale": ["down"]}
    logged = json.loads(capsys.readouterr().out.splitlines()[-1])  # the log line the CloudWatch metrics read
    assert (logged["event"], logged["failed"], logged["max_fail_streak"]) == ("poll", 1, 6)
