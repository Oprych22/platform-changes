"""Heuristic importance scoring, shared by the MCP server, the poller and the landing page.

Score = tag weights + source bias - low-value-title penalty. Deliberately simple and transparent: it is a heuristic,
and every consumer says so. When the model (classifier.py) has rated an item, effective() uses that rating instead.
"""
TAG_WEIGHTS = {"deprecation": 3, "breaking": 3, "deadline": 3, "security": 2, "pricing": 2, "policy": 2}
SOURCE_BIAS = {"apple": 1, "android": 1, "google-play": 1, "vercel": -1, "cloudflare": -1}  # store rules matter; two firehoses don't
LOW_VALUE_TITLES = ("version packages", "hello developer", "podcast", "wwdc", "meet with apple", "developer event")
IMPORTANCE_MIN = {"low": 0, "medium": 2, "high": 4}


def score(platform, title, tags):
    """tags: the comma-separated string stored in the database."""
    s = sum(TAG_WEIGHTS.get(t, 0) for t in tags.split(",") if t) + SOURCE_BIAS.get(platform, 0)
    if any(k in title.lower() for k in LOW_VALUE_TITLES):
        s -= 2
    return max(0, s)


def importance(s):
    return "high" if s >= 4 else "medium" if s >= 2 else "low"


MODEL_SCORE = {"high": 4, "medium": 2, "low": 0}  # same scale as the heuristic, so floors and sorting still work


def effective(row):
    """(score, importance, basis) for a changes row: the model rating if present, else the heuristic."""
    ai = row["ai_importance"] if "ai_importance" in row.keys() else None
    if ai in MODEL_SCORE:
        return MODEL_SCORE[ai], ai, "model"
    s = score(row["platform"], row["title"], row["tags"])
    return s, importance(s), "heuristic"
