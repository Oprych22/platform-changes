#!/usr/bin/env python3
"""Poll every source in sources.json and store new entries. Safe to run repeatedly (cron)."""
import difflib
import hashlib
import html
import http.client
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

from defusedxml import ElementTree as ET

import store

UA = "platform-changes-mcp/0.1 (feed reader; polite polling)"
HEALTHY = ("ok", "not-modified", "skipped", "baseline", "changed")
STALE_AFTER = 6  # consecutive failed polls (about 6 hours at one poll per hour) before a source counts as stale

MAX_BYTES = 25_000_000  # the largest source (Cloudflare's feed) was 10.7 MB on 2026-12-20
MIN_PAGE_CHARS = 300  # a "page" that extracts to less than this is treated as broken (like an empty feed)
RATE_LIMIT = int(os.environ.get("RATE_LIMIT", "40"))  # items rated by the model per hourly run (0 = off)
MIN_DIFF_CHARS = 30   # ignore page changes smaller than this (a ticking date, a counter): noise, not news

# Heuristic keyword tags. Deliberately simple and labelled as heuristic in the API.
TAG_RULES = {
    "deprecation": ("deprecat", "sunset", "end of life", "end-of-life", "retire", "discontinu"),
    "breaking": ("breaking", "removed", "no longer"),
    "deadline": ("deadline", "required", "requirement", "must ", "enforce"),
    "policy": ("policy", "guideline", "terms", "privacy"),
    "security": ("security", "vulnerab", "cve"),
    "pricing": ("pricing", "price", "billing", "free tier"),
}


class TooLarge(Exception):
    pass


def read(response):
    """The whole answer, or TooLarge: a vendor's mistake must not fill the function's memory."""
    data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise TooLarge
    if response.length:  # with a size given, read(n) does not complain when the connection drops early
        raise http.client.IncompleteRead(data, response.length)
    return data


def local(el):
    return el.tag.rsplit("}", 1)[-1]


def child_text(el, *names):
    """Text of the first child, in document order, with one of these names."""
    for c in el:
        if local(c) in names and (c.text or "").strip():
            return c.text.strip()
    return ""


def clean(text, limit=600):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def to_iso(raw):
    if not raw:
        return store.now()
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return store.now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def tag(title, summary):
    text = f"{title} {summary}".lower()
    return ",".join(t for t, kws in TAG_RULES.items() if any(k in text for k in kws))


def parse(data, source):
    root = ET.fromstring(data)
    out = []
    for el in root.iter():
        if local(el) not in ("item", "entry"):
            continue
        title = clean(child_text(el, "title"), 300)
        link = child_text(el, "link")
        if not link:  # Atom: <link href="..."/>
            for c in el:
                if local(c) == "link" and c.get("href") and c.get("rel", "alternate") == "alternate":
                    link = c.get("href")
                    break
        guid = child_text(el, "guid", "id") or link or title
        summary = clean(child_text(el, "summary", "description", "content", "encoded"))
        published = to_iso(child_text(el, "pubDate", "published") or child_text(el, "updated", "date"))
        if title:
            out.append({
                "id": f"{source['id']}:{guid}", "source": source["id"], "platform": source["platform"],
                "title": title, "url": link or source["site"], "published": published,
                "summary": summary, "tags": tag(title, summary),
            })
    return out


def _hash(*parts):
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def _conditional_headers(db, source):
    row = db.execute("SELECT etag, last_modified FROM feeds WHERE source=?", (source["id"],)).fetchone()
    headers = {"User-Agent": UA}
    if row and row["etag"]:
        headers["If-None-Match"] = row["etag"]
    if row and row["last_modified"]:
        headers["If-Modified-Since"] = row["last_modified"]
    return headers


def _store_entries(db, entries):
    """Insert new entries; detect EDITS to entries we already hold. Returns (new, edited)."""
    new = edited = 0
    for e in entries:
        h = _hash(e["title"], e["summary"])
        cur = db.execute(
            "INSERT OR IGNORE INTO changes(id,source,platform,title,url,published,summary,tags,first_seen,content_hash)"
            " VALUES(:id,:source,:platform,:title,:url,:published,:summary,:tags,:fs,:h)",
            {**e, "fs": store.now(), "h": h})
        if cur.rowcount:
            new += 1
            continue
        old = db.execute("SELECT content_hash FROM changes WHERE id=?", (e["id"],)).fetchone()
        if old["content_hash"] is None:  # entry stored before hashes existed: baseline it, do not call it an edit
            db.execute("UPDATE changes SET content_hash=? WHERE id=?", (h, e["id"]))
        elif old["content_hash"] != h:
            # Clearing the model rating makes the classifier re-rate the edited text on this or the next run.
            db.execute("UPDATE changes SET title=?, summary=?, tags=?, content_hash=?, revision=revision+1, updated_at=?,"
                       " ai_importance=NULL, ai_bad_answers=0 WHERE id=?", (e["title"], e["summary"], e["tags"], h, store.now(), e["id"]))
            edited += 1
    return new, edited


def _validators(status, etag, last_modified):
    """Remember these only after a good answer. Otherwise a broken one is "not modified" next time and looks healthy."""
    return (etag, last_modified) if status in HEALTHY else (None, None)


def poll_feed(source, db):
    status, new, edited, etag, lm = "ok", 0, 0, None, None
    try:
        r = urllib.request.urlopen(urllib.request.Request(source["url"], headers=_conditional_headers(db, source)), timeout=30)
        etag, lm = r.headers.get("ETag"), r.headers.get("Last-Modified")
        entries = parse(read(r), source)
        if not entries:  # HTTP 200 but nothing parsed: the vendor changed the feed format, or it is broken
            status = "empty-feed"
        new, edited = _store_entries(db, entries)
    except urllib.error.HTTPError as e:
        status = "not-modified" if e.code == 304 else f"http-{e.code}"
    except Exception as e:  # one bad feed must not stop the others
        status = f"error: {type(e).__name__}"
    return status, new, edited, *_validators(status, etag, lm)


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "header", "footer", "svg", "form", "button", "iframe"}

    def __init__(self):
        super().__init__()
        self.depth, self.lines = 0, []

    def handle_starttag(self, tag_, attrs):
        if tag_ in self.SKIP:
            self.depth += 1

    def handle_endtag(self, tag_):
        if tag_ in self.SKIP and self.depth:
            self.depth -= 1

    def handle_data(self, data):
        if not self.depth:
            data = re.sub(r"\s+", " ", data).strip()
            if data:
                self.lines.append(data)


def extract_text(markup):
    """Visible text as a list of lines. Long digit-only lines are per-request tokens, not content: drop them."""
    parser = _Text()
    parser.feed(markup)
    return [l for l in parser.lines if not re.fullmatch(r"[\d\s]{12,}", l)]


def _diff_page(source, db, lines):
    """Compare with the stored snapshot. Returns (new_entries, status): baseline | ok | changed."""
    text = "\n".join(lines)
    h = hashlib.sha256(text.encode()).hexdigest()
    now = store.now()
    old = db.execute("SELECT text, hash FROM pages WHERE source=?", (source["id"],)).fetchone()
    if old is None:
        db.execute("INSERT INTO pages(source,text,hash,fetched_at) VALUES(?,?,?,?)", (source["id"], text, h, now))
        return 0, "baseline"
    if old["hash"] == h:
        db.execute("UPDATE pages SET fetched_at=? WHERE source=?", (now, source["id"]))
        return 0, "ok"
    added, removed = [], []
    for d in difflib.unified_diff(old["text"].split("\n"), lines, n=0, lineterm=""):
        if d.startswith("+") and not d.startswith("+++"):
            added.append(d[1:])
        elif d.startswith("-") and not d.startswith("---"):
            removed.append(d[1:])
    # Always advance the snapshot, so a tiny change is absorbed once instead of piling up.
    db.execute("UPDATE pages SET text=?, hash=?, fetched_at=? WHERE source=?", (text, h, now, source["id"]))
    if sum(map(len, added)) + sum(map(len, removed)) < MIN_DIFF_CHARS:
        return 0, "ok"
    a, rm = " | ".join(added), " | ".join(removed)
    summary = ((f"Added: {a[:380]}" if added else "") + (f" Removed: {rm[:180]}" if removed else "")).strip()[:600]
    title = f"{source['name']}: page changed ({len(added)} lines added, {len(removed)} removed)"
    tags = ",".join(sorted(set(filter(None, tag(title, a).split(","))) | set(source.get("tags", []))))
    cur = db.execute(
        "INSERT OR IGNORE INTO changes(id,source,platform,title,url,published,summary,tags,first_seen,content_hash)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (f"{source['id']}:{h[:16]}", source["id"], source["platform"], title, source["site"], now, summary, tags, now, h[:16]))
    return cur.rowcount, "changed"


def poll_page(source, db):
    """Sources with no feed (policy pages): fetch the page, diff against the last version we saw."""
    status, new, etag, lm = "ok", 0, None, None
    try:
        r = urllib.request.urlopen(urllib.request.Request(source["url"], headers=_conditional_headers(db, source)), timeout=45)
        etag, lm = r.headers.get("ETag"), r.headers.get("Last-Modified")
        lines = extract_text(read(r).decode("utf-8", "replace"))
        if sum(map(len, lines)) < MIN_PAGE_CHARS:
            status = "empty-feed"
        else:
            new, status = _diff_page(source, db, lines)
    except urllib.error.HTTPError as e:
        status = "not-modified" if e.code == 304 else f"http-{e.code}"
    except Exception as e:
        status = f"error: {type(e).__name__}"
    return status, new, 0, *_validators(status, etag, lm)


def _record(db, source_id, etag, lm, status):
    healthy = "('" + "','".join(HEALTHY) + "')"
    db.execute(
        "INSERT INTO feeds(source,etag,last_modified,last_polled,last_status,fail_streak) VALUES(?,?,?,?,?,?)"
        " ON CONFLICT(source) DO UPDATE SET etag=COALESCE(excluded.etag,etag),"
        " last_modified=COALESCE(excluded.last_modified,last_modified),"
        " last_polled=excluded.last_polled, last_status=excluded.last_status,"
        f" fail_streak=CASE WHEN excluded.last_status IN {healthy} THEN 0 ELSE feeds.fail_streak + 1 END",
        (source_id, etag, lm, store.now(), status, 0 if status in HEALTHY else 1))
    db.commit()


def poll(source, db):
    """Returns (status, new, edited). Sources with min_interval_hours are skipped until that long has passed,
    but a failing one is tried on every poll, so that its alarm is not late."""
    hours = source.get("min_interval_hours", 0)
    if hours:
        row = db.execute("SELECT last_polled, fail_streak FROM feeds WHERE source=?", (source["id"],)).fetchone()
        if row and row["last_polled"] and not row["fail_streak"]:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row["last_polled"])
            if age < timedelta(hours=hours):
                return "skipped", 0, 0
    fetch = poll_page if source.get("kind") == "page" else poll_feed
    status, new, edited, etag, lm = fetch(source, db)
    _record(db, source["id"], etag, lm, status)
    db.commit()
    return status, new, edited


def run(rate_limit=0, time_left=lambda: 1e9):
    """Pull the shared DB (cloud mode), poll every source, rate up to rate_limit unrated items, push it back.
    Returns (per-source results, total, rating stats or None)."""
    store.pull()
    db = store.connect()
    results = []
    for s in store.SOURCES:
        status, new, edited = poll(s, db)
        streak = db.execute("SELECT fail_streak FROM feeds WHERE source=?", (s["id"],)).fetchone()
        results.append({"source": s["id"], "status": status, "new": new, "edited": edited,
                        "streak": streak[0] if streak else 0})
    total = db.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
    rating = None
    if rate_limit:
        import classifier
        try:
            rating = classifier.rate_pending(db, rate_limit, time_left)
        except Exception as e:  # noqa: BLE001 - rating is optional; never lose the poll because of it
            rating = {"rated": 0, "failed": 1, "stopped": "crash", "last_error": f"{type(e).__name__}: {e}"[:200]}
    db.close()
    store.push()
    return results, total, rating


def publish_digest():
    """Write the landing page's data file to the site bucket. A failure here must never fail the poll itself."""
    bucket = os.environ.get("SITE_BUCKET")
    if not bucket:
        return
    try:
        import boto3
        import digest
        db = store.connect()
        data = digest.build(db)
        db.close()
        boto3.client("s3").put_object(Bucket=bucket, Key="digest.json", Body=json.dumps(data).encode(),
                                      ContentType="application/json", CacheControl="public, max-age=300")
        print(json.dumps({"event": "digest_published", "items": len(data["items"])}))
    except Exception as e:
        print(json.dumps({"event": "digest_error", "error": type(e).__name__}))


def handler(event, context):
    """AWS Lambda entry point (scheduled)."""
    # {"rate_limit": N} in the event overrides the hourly cap (used for the one-off backfill).
    limit = int((event or {}).get("rate_limit", RATE_LIMIT))
    results, total, rating = run(limit, lambda: context.get_remaining_time_in_millis() / 1000)
    if rating is not None:
        print(json.dumps({"event": "rate", **rating}))
    publish_digest()
    # "failed" feeds a CloudWatch metric filter and alarm. "not-modified" is a healthy answer, not a failure.
    failed = sum(1 for r in results if r["status"] not in HEALTHY)
    # max_fail_streak feeds the SourceStale alarm: a single source failing for STALE_AFTER polls in a row.
    max_streak = max((r["streak"] for r in results), default=0)
    stale = [r["source"] for r in results if r["streak"] >= STALE_AFTER]
    print(json.dumps({"event": "poll", "total": total, "failed": failed, "max_fail_streak": max_streak,
                      "stale": stale, "edited": sum(r["edited"] for r in results), "results": results}))
    return {"total": total, "failed": failed, "max_fail_streak": max_streak, "stale": stale}


def main():
    results, total, _ = run(int(os.environ.get("RATE_LIMIT", "0")))  # local runs rate nothing unless asked
    for r in results:
        print(f"{r['source']:28} {r['status']:14} +{r['new']} ~{r['edited']}")
    print("total changes:", total)


if __name__ == "__main__":
    main()
