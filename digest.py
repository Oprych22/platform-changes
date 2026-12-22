"""The short, ranked list shown on the landing page. Used by the hourly poller (digest.json) and by site/build.py."""
from datetime import datetime, timedelta, timezone

import scoring

ROWS = 8
PER_PLATFORM = 2  # one noisy source must not take over the list


def pick(db, rows=ROWS, days=14):
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    items = []
    for r in db.execute("SELECT platform, title, tags, published, url, ai_importance FROM changes WHERE published >= ?",
                        (since,)):
        s, imp, basis = scoring.effective(r)
        items.append({"platform": r["platform"], "title": r["title"], "published": r["published"],
                      "url": r["url"], "score": s, "importance": imp, "basis": basis})
    items.sort(key=lambda i: (i["score"], i["published"]), reverse=True)
    chosen, per = [], {}
    for floor in (2, 0):  # medium/high first; only fill with weaker items if there are not enough
        for i in items:
            if len(chosen) >= rows:
                break
            if i in chosen or i["score"] < floor or per.get(i["platform"], 0) >= PER_PLATFORM:
                continue
            chosen.append(i)
            per[i["platform"]] = per.get(i["platform"], 0) + 1
    chosen.sort(key=lambda i: i["published"], reverse=True)
    return chosen


def build(db):
    return {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "items": pick(db)}
