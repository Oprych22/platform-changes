"""Model-based importance rating (Amazon Bedrock, Claude Haiku 4.5 via the EU inference profile).

Rates stored items that have no rating yet, newest first, at a pace under the account's per-minute quota.
Every failure is non-fatal: an unrated item keeps the keyword heuristic from scoring.py.
"""
import json
import os
import re
import time

import store

MODEL = os.environ.get("BEDROCK_MODEL", "eu.anthropic.claude-haiku-4-5-20251001-v1:0")
REGION = os.environ.get("BEDROCK_REGION", os.environ.get("AWS_REGION", "eu-north-1"))
DEFAULT_LIMIT = 40          # per hourly run: caps cost (about $0.02/run worst case) and run time
MIN_INTERVAL = 60 / 45      # seconds between calls; the account quota is 50 requests/minute
MAX_CONSECUTIVE_FAILS = 3   # stop early if Bedrock is down or access was revoked
MAX_BAD_ANSWERS = 2         # then the item keeps its keyword score; must stay under the RatingFailing alarm's 3 runs in a row
WAITING = f"ai_importance IS NULL AND ai_bad_answers < {MAX_BAD_ANSWERS}"
LEVELS = ("high", "medium", "low")

PROMPT = """You rate how important a platform change is for a developer who ships apps or web services on that platform.
high = action likely needed (breaking change, removal, deprecation with a date, store policy or deadline, security fix, pricing change).
medium = useful to know (notable new capability, behaviour change that rarely breaks things).
low = no action needed (minor feature, marketing, events, routine releases).
Return only JSON: {"importance": "high|medium|low", "reason": "<= 12 words"}

Platform: %s
Title: %s
Summary: %s"""


def _parse(text):
    """The model sometimes wraps its JSON in a code fence, so take the first {...} block."""
    m = re.search(r"\{.*\}", text, re.S)
    d = json.loads(m.group(0)) if m else {}
    level = str(d.get("importance", "")).lower()
    if level not in LEVELS:
        raise ValueError(f"bad importance: {level!r}")
    return level, str(d.get("reason", ""))[:160]


def rate_pending(db, limit=DEFAULT_LIMIT, time_left=lambda: 1e9, client=None):
    """Rate up to `limit` unrated items. time_left() returns seconds remaining in the run. Returns stats."""
    rows = db.execute("SELECT id, platform, title, COALESCE(summary,'') AS summary FROM changes"
                      f" WHERE {WAITING} ORDER BY published DESC LIMIT ?", (limit,)).fetchall()
    stats = {"rated": 0, "failed": 0, "in_tokens": 0, "out_tokens": 0, "stopped": None}
    if not rows:
        return stats
    if client is None:
        import boto3
        client = boto3.client("bedrock-runtime", region_name=REGION)
    fails, last = 0, 0.0
    for r in rows:
        if time_left() < 45:  # leave time to commit, push the DB and publish the digest
            stats["stopped"] = "time"
            break
        time.sleep(max(0.0, last + MIN_INTERVAL - time.monotonic()))
        last = time.monotonic()
        try:
            resp = client.converse(
                modelId=MODEL, inferenceConfig={"maxTokens": 120, "temperature": 0},
                messages=[{"role": "user", "content": [{"text": PROMPT % (r["platform"], r["title"], r["summary"][:1500])}]}])
            answer = "".join(part.get("text", "") for part in resp["output"]["message"]["content"])
            try:
                level, reason = _parse(answer)
            except ValueError:  # the model answered, but without a rating: only this counts against the item, an outage does not
                db.execute("UPDATE changes SET ai_bad_answers=ai_bad_answers+1 WHERE id=?", (r["id"],))
                stats["last_bad_answer"] = {"id": r["id"], "answer": answer[:300]}
                raise
        except Exception as e:  # noqa: BLE001 - any failure falls back to the heuristic
            stats["failed"] += 1
            fails += 1
            stats["last_error"] = f"{type(e).__name__}: {e}"[:200]
            if fails >= MAX_CONSECUTIVE_FAILS or "Throttling" in type(e).__name__:
                stats["stopped"] = "errors"
                break
            continue
        fails = 0
        stats["rated"] += 1
        stats["in_tokens"] += resp["usage"]["inputTokens"]
        stats["out_tokens"] += resp["usage"]["outputTokens"]
        db.execute("UPDATE changes SET ai_importance=?, ai_reason=?, ai_model=?, ai_rated_at=? WHERE id=?",
                   (level, reason, MODEL, store.now(), r["id"]))
        if stats["rated"] % 20 == 0:
            db.commit()
    db.commit()
    stats["pending"] = db.execute(f"SELECT COUNT(*) FROM changes WHERE {WAITING}").fetchone()[0]
    return stats
