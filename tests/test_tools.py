from datetime import datetime, timedelta, timezone

import pytest

import server
import store


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


@pytest.fixture
def add(db):
    def _add(id_, days=1, platform="github", title="A title", summary="", tags="", **more):
        row = {"id": id_, "source": "github-changelog", "platform": platform, "title": title, "url": f"https://example.com/{id_}",
               "published": ago(days), "summary": summary, "tags": tags, "first_seen": ago(days), **more}
        db.execute(f"INSERT INTO changes({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))
        db.commit()
    return _add


def ids(rows):
    return [r["id"] for r in rows]


def test_recent_changes_come_newest_first_within_the_window(add):
    add("older", days=5)
    add("newest", days=1)
    add("outside", days=20)
    assert ids(server.recent_changes()) == ["newest", "older"]


def test_recent_changes_filters_by_platform_and_tag(add):
    add("a", platform="apple", tags="policy,security")
    add("b", platform="apple", tags="policy")
    add("c", platform="github", tags="security")
    assert ids(server.recent_changes(platform="Apple", tag="Security")) == ["a"]


def test_importance_filter_looks_past_unimportant_items(add):
    for i in range(30):
        add(f"noise-{i}", days=1)
    add("matters", days=3, tags="breaking,deadline")
    assert ids(server.recent_changes(min_importance="high", limit=5)) == ["matters"]


def test_old_post_edited_lately_shows_up_by_updated(add):
    add("edited", days=60, updated_at=ago(1), revision=1)
    assert ids(server.recent_changes()) == []
    (row,) = server.recent_changes(by="updated")
    assert (row["id"], row["revision"]) == ("edited", 1)


@pytest.mark.parametrize("limit, expected", [(-5, 1), (0, 1), (10**30, 50)])
def test_limit_is_held_to_its_range(add, limit, expected):
    for i in range(60):
        add(str(i), title="same words")
    assert len(server.recent_changes(limit=limit)) == expected
    assert len(server.search_changes("same words", limit=limit)) == expected


@pytest.mark.parametrize("days, expected", [(-5, ["today"]), (0, ["today"]), (10**30, ["today", "old"])])
def test_days_are_held_to_their_range(add, days, expected):
    add("today", days=0.5)
    add("old", days=80)
    add("ancient", days=200)
    assert ids(server.recent_changes(days=days)) == expected


def test_rating_by_the_model_wins_and_says_why(add):
    add("rated", tags="breaking,deadline", ai_importance="low", ai_reason="Only a beta.")
    add("unrated", days=2, tags="breaking,deadline")
    rated, unrated = server.recent_changes()
    assert (rated["importance"], rated["importance_basis"], rated["importance_reason"]) == ("low", "model", "Only a beta.")
    assert (unrated["importance"], unrated["importance_basis"]) == ("high", "heuristic")
    assert "importance_reason" not in unrated


def test_lists_shorten_the_summary_and_get_change_gives_it_whole(add):
    add("long", summary="word " * 100)
    assert len(server.recent_changes()[0]["summary"]) == 240
    assert server.get_change("long")["summary"] == "word " * 100


def test_unknown_change_is_an_answer_not_a_crash(db):
    assert server.get_change("nope") == {"error": "unknown change id"}


@pytest.mark.parametrize("query, expected", [("100%", ["percent"]), ("a_b", ["underscore"]), ("c\\d", ["backslash"]), ("CUTS", ["percent"])])
def test_search_takes_the_text_literally(add, query, expected):
    add("percent", title="Vercel cuts 100% of fees")
    add("number", title="1000 new things")
    add("underscore", summary="set a_b to true")
    add("letters", summary="set axb to true")
    add("backslash", summary="in c\\d only")
    assert ids(server.search_changes(query)) == expected


def test_tag_is_taken_literally(add):
    add("tagged", tags="policy")
    assert server.recent_changes(tag="%") == []


def test_digest_ranks_by_importance_within_each_platform(add):
    add("minor", platform="apple", days=1)
    add("major", platform="apple", days=3, tags="breaking,deadline")
    add("other", platform="github", days=2)
    digest = server.weekly_digest(per_platform=1)["platforms"]
    assert {k: (v["total_changes"], ids(v["top"])) for k, v in digest.items()} == {"apple": (2, ["major"]), "github": (1, ["other"])}


def test_digest_can_be_limited_to_platforms(add):
    add("a", platform="apple")
    add("b", platform="github")
    assert list(server.weekly_digest(platforms=["Apple"])["platforms"]) == ["apple"]


def test_sources_show_when_they_were_last_read(add, db):
    add("one")
    db.execute("INSERT INTO feeds(source,last_polled,last_status) VALUES('github-changelog','2026-12-01T00:00:00+00:00','ok')")
    db.commit()
    listed = {s["source"]: s for s in server.list_sources()}
    assert len(listed) == len(store.SOURCES)
    assert (listed["github-changelog"]["items"], listed["github-changelog"]["last_status"]) == (1, "ok")
    assert listed["apple-developer-news"]["last_polled"] is None


def test_search_gives_the_newest_first(add):
    add("old", days=9, title="same words")
    add("new", days=1, title="same words")
    assert ids(server.search_changes("same")) == ["new", "old"]


def test_by_updated_sorts_by_the_edit(add):
    add("edited-first", days=3, updated_at=ago(2), revision=1)
    add("edited-last", days=5, updated_at=ago(1), revision=1)
    assert ids(server.recent_changes(by="updated")) == ["edited-last", "edited-first"]


@pytest.mark.parametrize("asked, expected", [(-1, 1), (0, 1), (10**30, 10)])
def test_digest_size_is_held_to_its_range(add, asked, expected):
    for i in range(15):
        add(str(i))
    assert len(server.weekly_digest(per_platform=asked)["platforms"]["github"]["top"]) == expected


@pytest.mark.parametrize("asked, expected", [(-1, 1), (10**30, 30)])
def test_digest_window_is_held_to_its_range(db, asked, expected):
    assert server.weekly_digest(days=asked)["days"] == expected
