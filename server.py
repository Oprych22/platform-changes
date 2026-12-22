#!/usr/bin/env python3
"""MCP server: live feed of changes to platforms that apps depend on.

    python server.py                      # stdio (local clients)
    python server.py --http [--port N]    # streamable HTTP (hosted)
"""
import argparse
import json
import re
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone

from mcp.server.mcpserver import MCPServer

import scoring
import store

INSTRUCTIONS = """Live, sourced feed of changes to platforms that apps depend on: Apple and Android developer
news, GitHub, Vercel, Cloudflare, Expo, Supabase and Firebase, plus the Google Play and Apple App Store policy pages.
Use it BEFORE answering from memory about a platform's current rules, deprecations or behaviour, because training data
is stale. Every item carries the official source URL, the published date and the time we first saw it. Items with
source_kind "page" are detected by comparing a policy page with the last version we saw: the summary shows what was
added and removed, and "published" is when we detected it, not when the vendor changed it. If a vendor edits an old
post, the item shows revision and updated_at. Importance is rated by an AI model (Claude Haiku 4.5) where
importance_basis is "model", with a short importance_reason; otherwise it is a keyword heuristic. Tags are keyword
heuristics. Neither is a verified classification: always read the summary and follow the source URL before acting.
Start with weekly_digest for a short, ranked overview; use recent_changes with min_importance="medium" to cut noise."""

mcp = MCPServer("platform-changes", instructions=INSTRUCTIONS)

_KIND = {x["id"]: x.get("kind", "feed") for x in store.SOURCES}


def _db():
    store.pull()  # cloud mode: refresh the shared DB if the poller published a new one
    return store.connect()


def _log(tool, args, n):
    # stderr, never stdout: stdio transport uses stdout for the protocol. Lambda ships stderr to CloudWatch.
    print(json.dumps({"event": "tool_call", "tool": tool, "args": args, "results": n}, default=str)[:600],
          file=sys.stderr, flush=True)
    if not store.BUCKET:  # local mode also keeps a durable count in SQLite
        with closing(store.connect()) as db:
            db.execute("INSERT INTO calls(ts,tool,args,results) VALUES(?,?,?,?)",
                       (store.now(), tool, json.dumps(args, default=str)[:300], n))
            db.commit()


def _like(text):
    """A LIKE pattern that finds exactly this text. Use with ESCAPE '\\'."""
    return "%" + re.sub(r"([\\%_])", r"\\\1", text.lower()) + "%"


def _row(r, full=False):
    d = {"id": r["id"], "platform": r["platform"], "source": r["source"], "title": r["title"],
         "published": r["published"], "tags": [t for t in r["tags"].split(",") if t],
         "source_url": r["url"], "first_seen": r["first_seen"]}
    d["source_kind"] = _KIND.get(r["source"], "feed")
    if r["revision"]:  # the vendor edited this entry after we first stored it
        d["revision"], d["updated_at"] = r["revision"], r["updated_at"]
    d["score"], d["importance"], d["importance_basis"] = scoring.effective(r)
    if d["importance_basis"] == "model" and r["ai_reason"]:
        d["importance_reason"] = r["ai_reason"]
    d["summary"] = r["summary"] if full else r["summary"][:240]
    return d


@mcp.tool()
def list_sources() -> list[dict]:
    """List the platforms and official sources this feed monitors, with last poll time and item counts."""
    out = []
    with closing(_db()) as db:
        for s in store.SOURCES:
            f = db.execute("SELECT last_polled, last_status FROM feeds WHERE source=?", (s["id"],)).fetchone()
            n = db.execute("SELECT COUNT(*) FROM changes WHERE source=?", (s["id"],)).fetchone()[0]
            out.append({"source": s["id"], "name": s["name"], "platform": s["platform"], "category": s["category"],
                        "kind": s.get("kind", "feed"), "official_page": s["site"], "items": n,
                        "last_polled": f["last_polled"] if f else None, "last_status": f["last_status"] if f else None})
    _log("list_sources", {}, len(out))
    return out


@mcp.tool()
def recent_changes(platform: str | None = None, tag: str | None = None, days: int = 14, limit: int = 20,
                   min_importance: str = "low", by: str = "published") -> list[dict]:
    """Recent platform changes, newest first.

    platform: filter by platform (apple, android, google-play, github, vercel, cloudflare, expo, supabase, firebase).
    tag: filter by heuristic tag (deprecation, breaking, deadline, policy, security, pricing).
    days: look-back window (max 90). limit: max items (max 50). Summaries are truncated; use get_change for full text.
    min_importance: "low" (everything), "medium" or "high" to drop routine release noise. Importance is AI-rated or heuristic (see importance_basis).
    by: "published" (default) or "updated", which also surfaces old posts the vendor edited recently.
    """
    days, limit = max(1, min(days, 90)), max(1, min(limit, 50))
    floor = scoring.IMPORTANCE_MIN.get(min_importance, 0)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    col = "COALESCE(updated_at, published)" if by == "updated" else "published"
    sql, params = f"SELECT * FROM changes WHERE {col} >= ?", [since]
    if platform:
        sql += " AND platform = ?"
        params.append(platform.lower())
    if tag:
        sql += " AND (',' || tags || ',') LIKE ? ESCAPE '\\'"
        params.append(_like(f",{tag},"))
    sql += f" ORDER BY {col} DESC LIMIT ?"
    params.append(limit if floor == 0 else 2000)  # filtering by importance happens after the query
    with closing(_db()) as db:
        rows = [_row(r) for r in db.execute(sql, params)]
    rows = [r for r in rows if r["score"] >= floor][:limit]
    _log("recent_changes", {"platform": platform, "tag": tag, "days": days, "limit": limit,
                            "min_importance": min_importance, "by": by}, len(rows))
    return rows


@mcp.tool()
def weekly_digest(platforms: list[str] | None = None, days: int = 7, per_platform: int = 5) -> dict:
    """Short ranked overview: the most important recent changes grouped by platform. Best first call.

    platforms: limit to these platforms (apple, android, google-play, github, vercel, cloudflare, expo, supabase, firebase); default all.
    days: look-back window (max 30). per_platform: items per platform (max 10).
    Ranking is by importance (AI-rated, heuristic fallback), then recency. Read the source_url before acting on any item.
    """
    days, per_platform = max(1, min(days, 30)), max(1, min(per_platform, 10))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with closing(_db()) as db:
        rows = [_row(r) for r in db.execute("SELECT * FROM changes WHERE published >= ?", (since,))]
    wanted = {p.lower() for p in platforms} if platforms else None
    groups = {}
    for r in rows:
        if wanted is None or r["platform"] in wanted:
            groups.setdefault(r["platform"], []).append(r)
    digest = {}
    for plat, items in sorted(groups.items()):
        items.sort(key=lambda r: (r["score"], r["published"]), reverse=True)
        digest[plat] = {"total_changes": len(items), "top": items[:per_platform]}
    _log("weekly_digest", {"platforms": platforms, "days": days, "per_platform": per_platform}, len(digest))
    return {"since": since, "days": days, "platforms": digest}


@mcp.tool()
def search_changes(query: str, limit: int = 20) -> list[dict]:
    """Case-insensitive text search over change titles and summaries, newest first. limit max 50."""
    limit = max(1, min(limit, 50))
    like = _like(query)
    with closing(_db()) as db:
        rows = [_row(r) for r in db.execute(
            "SELECT * FROM changes WHERE lower(title) LIKE ? ESCAPE '\\' OR lower(summary) LIKE ? ESCAPE '\\'"
            " ORDER BY published DESC LIMIT ?",
            (like, like, limit))]
    _log("search_changes", {"query": query, "limit": limit}, len(rows))
    return rows


@mcp.tool()
def get_change(change_id: str) -> dict:
    """Full stored record for one change id (as returned by the other tools), including the full summary."""
    with closing(_db()) as db:
        r = db.execute("SELECT * FROM changes WHERE id = ?", (change_id,)).fetchone()
    _log("get_change", {"id": change_id}, 1 if r else 0)
    return _row(r, full=True) if r else {"error": "unknown change id"}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", action="store_true")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    if args.http:
        # stateless: no per-session memory, so it can run behind a load balancer or on serverless
        mcp.run(transport="streamable-http", host=args.host, port=args.port, stateless_http=True)
    else:
        mcp.run()
