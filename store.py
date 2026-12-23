"""SQLite store shared by the poller and the MCP server.

Local mode (default): data/changes.db on disk.
Cloud mode (CHANGES_S3_BUCKET set): the same SQLite file lives in /tmp and is synced to/from S3.
The poller is the only writer of the shared file; the server only reads it.
"""
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent
BUCKET = os.environ.get("CHANGES_S3_BUCKET")
S3_KEY = "changes.db"
DB_PATH = Path("/tmp/changes.db") if BUCKET else Path(os.environ.get("CHANGES_DB", ROOT / "data" / "changes.db"))
SOURCES = json.loads((ROOT / "sources.json").read_text())

SCHEMA = """
CREATE TABLE IF NOT EXISTS changes (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, platform TEXT NOT NULL,
    title TEXT NOT NULL, url TEXT, published TEXT, summary TEXT,
    tags TEXT NOT NULL DEFAULT '', first_seen TEXT NOT NULL,
    content_hash TEXT, updated_at TEXT, revision INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_changes_pub ON changes(published);
CREATE TABLE IF NOT EXISTS feeds (
    source TEXT PRIMARY KEY, etag TEXT, last_modified TEXT, last_polled TEXT, last_status TEXT,
    fail_streak INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pages (
    source TEXT PRIMARY KEY, text TEXT NOT NULL, hash TEXT NOT NULL, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calls (
    ts TEXT NOT NULL, tool TEXT NOT NULL, args TEXT, results INTEGER
);
"""

MIGRATIONS = [
    ("feeds", "fail_streak", "INTEGER NOT NULL DEFAULT 0"),
    ("changes", "content_hash", "TEXT"),
    ("changes", "updated_at", "TEXT"),
    ("changes", "revision", "INTEGER NOT NULL DEFAULT 0"),
    # Model rating (classifier.py). NULL = not rated yet; the keyword heuristic is used instead.
    ("changes", "ai_importance", "TEXT"),
    ("changes", "ai_reason", "TEXT"),
    ("changes", "ai_model", "TEXT"),
    ("changes", "ai_rated_at", "TEXT"),
    ("changes", "ai_bad_answers", "INTEGER NOT NULL DEFAULT 0"),  # replies without a usable rating; see classifier.MAX_BAD_ANSWERS
]

_etag = None  # ETag of the S3 object we last downloaded (per warm Lambda container)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _s3():
    import boto3  # provided by the Lambda runtime; only needed in cloud mode
    return boto3.client("s3")


def pull():
    """Cloud mode: refresh the local copy if the S3 object changed. Returns False if no DB exists yet."""
    global _etag
    if not BUCKET:
        return True
    from botocore.exceptions import ClientError
    kwargs = {"Bucket": BUCKET, "Key": S3_KEY}
    if _etag and DB_PATH.exists():
        kwargs["IfNoneMatch"] = _etag
    try:
        r = _s3().get_object(**kwargs)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("304", "NotModified"):
            return True
        if code in ("NoSuchKey", "404"):
            return False
        raise
    tmp = DB_PATH.with_suffix(".tmp")
    tmp.write_bytes(r["Body"].read())
    os.replace(tmp, DB_PATH)  # atomic: a reader never sees a half-written file
    _etag = r["ETag"]
    return True


def push():
    """Cloud mode: upload the local DB. Call only after closing every connection."""
    if BUCKET:
        _s3().upload_file(str(DB_PATH), BUCKET, S3_KEY)


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    # Migrations: databases created before a column existed (the one already in S3) get it added in place.
    for table, column, ddl in MIGRATIONS:
        if column not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            db.commit()
    # Before version 1 the poller also kept the ETag of a broken answer, which then looked healthy. Forget them all once.
    if db.execute("PRAGMA user_version").fetchone()[0] < 1:
        db.execute("UPDATE feeds SET etag=NULL, last_modified=NULL")
        db.execute("PRAGMA user_version = 1")
        db.commit()
    return db
