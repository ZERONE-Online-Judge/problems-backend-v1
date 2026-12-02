import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from .config import settings


SCHEMA = """
CREATE TABLE IF NOT EXISTS publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_revision INTEGER NOT NULL,
    digest TEXT NOT NULL,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    title TEXT NOT NULL,
    document TEXT NOT NULL,
    judge_spec TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
    requested_at TEXT NOT NULL,
    reviewed_at TEXT,
    reviewer_id TEXT,
    review_note TEXT,
    UNIQUE(source_kind, source_id, source_revision, digest)
);
CREATE INDEX IF NOT EXISTS publications_status ON publications(status, id);
CREATE TABLE IF NOT EXISTS submissions (
    id TEXT PRIMARY KEY,
    problem_id INTEGER NOT NULL REFERENCES publications(id),
    account_id TEXT NOT NULL,
    author_handle TEXT,
    language TEXT NOT NULL,
    source_code TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'waiting',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    lease_until REAL NOT NULL DEFAULT 0,
    run_id TEXT,
    progress_current INTEGER NOT NULL DEFAULT 0,
    progress_total INTEGER NOT NULL DEFAULT 0,
    runtime_ms INTEGER,
    memory_kb INTEGER,
    score INTEGER,
    message TEXT
);
CREATE INDEX IF NOT EXISTS submission_owner ON submissions(account_id, created_at DESC);
CREATE INDEX IF NOT EXISTS submission_job ON submissions(status, next_attempt_at, lease_until);
CREATE INDEX IF NOT EXISTS submission_problem_stats ON submissions(problem_id, status, account_id);
CREATE INDEX IF NOT EXISTS submission_recent_stats ON submissions(created_at, status, problem_id, account_id);
CREATE TABLE IF NOT EXISTS submission_batch_runs (
    submission_id TEXT NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    batch_index INTEGER NOT NULL CHECK(batch_index >= 0),
    operation_id TEXT NOT NULL UNIQUE,
    case_orders TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempted INTEGER NOT NULL DEFAULT 0 CHECK(attempted IN (0,1)),
    result TEXT,
    PRIMARY KEY(submission_id, batch_index)
);
CREATE TABLE IF NOT EXISTS editor_nonces (
    nonce TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
"""


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def connect():
    db = sqlite3.connect(settings.data_dir / "problems.sqlite3", timeout=10, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    try:
        with db:
            yield db
    finally:
        db.close()


def get_db():
    with connect() as db:
        yield db


def init_db():
    from .community import init_community
    from .groups import init_groups
    from .workbooks import init_workbooks

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "packages").mkdir(exist_ok=True)
    with connect() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(submissions)")}
        if "author_handle" not in columns:
            db.execute("ALTER TABLE submissions ADD COLUMN author_handle TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS submission_public_latest ON submissions(created_at DESC, id DESC)")
        db.execute("CREATE INDEX IF NOT EXISTS submission_public_handle ON submissions(author_handle, created_at DESC, id DESC)")
        db.commit()
        init_community(db)
        init_groups(db)
        init_workbooks(db)
