import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from .config import settings
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST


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
    current_revision_id INTEGER REFERENCES problem_revisions(id),
    revision_number INTEGER,
    revision_created_at TEXT,
    UNIQUE(source_kind, source_id, source_revision, digest)
);
CREATE INDEX IF NOT EXISTS publications_status ON publications(status, id);
-- Cover approved source scans without reading the statement JSON per problem.
CREATE INDEX IF NOT EXISTS publications_approved_attribution
    ON publications(status, json_extract(document,'$.attribution_id')) WHERE status='approved';
CREATE TABLE IF NOT EXISTS submissions (
    id TEXT PRIMARY KEY,
    problem_id INTEGER NOT NULL REFERENCES publications(id),
    account_id TEXT NOT NULL,
    author_handle TEXT,
    language TEXT NOT NULL,
    language_catalog TEXT NOT NULL DEFAULT '__CATALOG__',
    language_catalog_digest TEXT DEFAULT '__DIGEST__',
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
    message TEXT,
    execution_id TEXT,
    execution_actor_id TEXT,
    execution_started_at TEXT,
    problem_revision_id INTEGER REFERENCES problem_revisions(id)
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
CREATE TABLE IF NOT EXISTS problem_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    problem_id INTEGER NOT NULL REFERENCES publications(id),
    number INTEGER NOT NULL CHECK(number > 0),
    digest TEXT NOT NULL,
    asset_digest TEXT NOT NULL,
    document_digest TEXT NOT NULL,
    title TEXT NOT NULL,
    document TEXT NOT NULL,
    judge_spec TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(problem_id, number)
);
CREATE TABLE IF NOT EXISTS problem_revision_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    problem_id INTEGER NOT NULL REFERENCES publications(id),
    revision_id INTEGER NOT NULL REFERENCES problem_revisions(id),
    previous_revision_id INTEGER NOT NULL REFERENCES problem_revisions(id),
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS problem_change_proposals (
    id TEXT PRIMARY KEY,
    problem_id INTEGER NOT NULL REFERENCES publications(id),
    expected_revision INTEGER NOT NULL REFERENCES problem_revisions(id),
    kind TEXT NOT NULL CHECK(kind IN ('package','judge','testcase')),
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    changes TEXT NOT NULL,
    preserve_statement INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    upload_digest TEXT,
    digest TEXT,
    validated TEXT,
    error TEXT,
    lease_until REAL NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    applied_revision_id INTEGER REFERENCES problem_revisions(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS problem_proposal_jobs ON problem_change_proposals(status,next_attempt_at,lease_until);
CREATE TABLE IF NOT EXISTS problem_proposal_files (
    proposal_id TEXT NOT NULL REFERENCES problem_change_proposals(id),
    slot TEXT NOT NULL,
    digest TEXT NOT NULL,
    size INTEGER NOT NULL,
    PRIMARY KEY(proposal_id,slot)
);
CREATE TABLE IF NOT EXISTS rejudge_requests (
    id TEXT PRIMARY KEY,
    problem_id INTEGER NOT NULL REFERENCES publications(id),
    target_revision_id INTEGER NOT NULL REFERENCES problem_revisions(id),
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submission_rejudges (
    request_id TEXT PRIMARY KEY REFERENCES rejudge_requests(id),
    operation_id TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS rejudge_legacy_skips (
    request_id TEXT PRIMARY KEY REFERENCES rejudge_requests(id),
    skipped_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rejudge_items (
    request_id TEXT NOT NULL REFERENCES rejudge_requests(id),
    submission_id TEXT NOT NULL REFERENCES submissions(id),
    execution_id TEXT NOT NULL UNIQUE,
    target_revision_id INTEGER NOT NULL REFERENCES problem_revisions(id),
    status TEXT NOT NULL,
    finished_at TEXT,
    PRIMARY KEY(request_id,submission_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS rejudge_one_active_target ON rejudge_items(submission_id,target_revision_id)
    WHERE status IN ('waiting','running');
CREATE TABLE IF NOT EXISTS submission_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id TEXT NOT NULL REFERENCES submissions(id),
    execution_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    problem_revision_id INTEGER NOT NULL REFERENCES problem_revisions(id),
    receipt TEXT NOT NULL,
    archived_at TEXT NOT NULL,
    rejudge_request_id TEXT NOT NULL REFERENCES rejudge_requests(id),
    UNIQUE(submission_id,execution_id)
);
CREATE TABLE IF NOT EXISTS submission_attempt_batches (
    attempt_id INTEGER NOT NULL REFERENCES submission_attempts(id),
    operation_id TEXT NOT NULL,
    batch_index INTEGER NOT NULL,
    case_orders TEXT NOT NULL,
    status TEXT NOT NULL,
    attempted INTEGER NOT NULL,
    result TEXT,
    PRIMARY KEY(attempt_id,batch_index)
);
CREATE INDEX IF NOT EXISTS historical_operation_actor ON submission_attempt_batches(operation_id);
CREATE TRIGGER IF NOT EXISTS submission_attempts_immutable_update BEFORE UPDATE ON submission_attempts
BEGIN SELECT RAISE(ABORT, 'Submission attempts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS submission_attempts_immutable_delete BEFORE DELETE ON submission_attempts
BEGIN SELECT RAISE(ABORT, 'Submission attempts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS submission_attempt_batches_immutable_update BEFORE UPDATE ON submission_attempt_batches
BEGIN SELECT RAISE(ABORT, 'Submission batch history is immutable'); END;
CREATE TRIGGER IF NOT EXISTS submission_attempt_batches_immutable_delete BEFORE DELETE ON submission_attempt_batches
BEGIN SELECT RAISE(ABORT, 'Submission batch history is immutable'); END;
CREATE TRIGGER IF NOT EXISTS problem_revisions_immutable_update BEFORE UPDATE ON problem_revisions
BEGIN SELECT RAISE(ABORT, 'Problem revisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS problem_revisions_immutable_delete BEFORE DELETE ON problem_revisions
BEGIN SELECT RAISE(ABORT, 'Problem revisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS submission_revision_problem_insert BEFORE INSERT ON submissions
WHEN NEW.problem_revision_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM problem_revisions WHERE id=NEW.problem_revision_id AND problem_id=NEW.problem_id)
BEGIN SELECT RAISE(ABORT, 'Submission revision belongs to another problem'); END;
CREATE TRIGGER IF NOT EXISTS submission_revision_problem_update BEFORE UPDATE OF problem_revision_id,problem_id ON submissions
WHEN NEW.problem_revision_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM problem_revisions WHERE id=NEW.problem_revision_id AND problem_id=NEW.problem_id)
BEGIN SELECT RAISE(ABORT, 'Submission revision belongs to another problem'); END;
"""
SCHEMA = SCHEMA.replace("__CATALOG__", CATALOG_ID).replace("__DIGEST__", CATALOG_DIGEST)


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
    from .publication_updates import init_updates
    from .revisions import ensure_current_revision, pin_legacy_submissions

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "packages").mkdir(exist_ok=True)
    with connect() as db:
        db.execute("PRAGMA journal_mode = WAL")
        # Older schemas do not have the pinned submission column referenced by
        # the new triggers. Add it before executing the additive schema.
        columns = {row["name"] for row in db.execute("PRAGMA table_info(submissions)")}
        if columns and "problem_revision_id" not in columns:
            db.execute("ALTER TABLE submissions ADD COLUMN problem_revision_id INTEGER REFERENCES problem_revisions(id)")
            db.commit()
        rejudge_columns = {row["name"] for row in db.execute("PRAGMA table_info(rejudge_items)")}
        if rejudge_columns and "target_revision_id" not in rejudge_columns:
            db.execute("ALTER TABLE rejudge_items ADD COLUMN target_revision_id INTEGER REFERENCES problem_revisions(id)")
            db.execute("""UPDATE rejudge_items SET target_revision_id=(SELECT target_revision_id FROM rejudge_requests
                          WHERE rejudge_requests.id=rejudge_items.request_id)""")
        db.execute("DROP INDEX IF EXISTS rejudge_one_active_submission")
        db.commit()
        if columns and "language_catalog" not in columns:
            db.execute("ALTER TABLE submissions ADD COLUMN language_catalog TEXT NOT NULL DEFAULT 'legacy-v1'")
        if columns and "language_catalog_digest" not in columns:
            db.execute("ALTER TABLE submissions ADD COLUMN language_catalog_digest TEXT")
        db.commit()
        db.executescript(SCHEMA.replace("__CATALOG__", CATALOG_ID).replace("__DIGEST__", CATALOG_DIGEST))
        db.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(submissions)")}
        if "author_handle" not in columns:
            db.execute("ALTER TABLE submissions ADD COLUMN author_handle TEXT")
        for name in ("execution_id", "execution_started_at", "execution_actor_id"):
            if name not in columns:
                db.execute(f"ALTER TABLE submissions ADD COLUMN {name} TEXT")
        if "problem_revision_id" not in columns:
            db.execute("ALTER TABLE submissions ADD COLUMN problem_revision_id INTEGER REFERENCES problem_revisions(id)")
        publication_columns = {row["name"] for row in db.execute("PRAGMA table_info(publications)")}
        for name, kind in (("current_revision_id", "INTEGER REFERENCES problem_revisions(id)"),
                           ("revision_number", "INTEGER"), ("revision_created_at", "TEXT")):
            if name not in publication_columns:
                db.execute(f"ALTER TABLE publications ADD COLUMN {name} {kind}")
        for row in db.execute("SELECT id FROM publications").fetchall():
            revision = ensure_current_revision(db, row["id"])
            pin_legacy_submissions(db, row["id"], revision["id"])
        from .submission_sharing import init_sharing
        init_sharing(db)
        db.execute("CREATE INDEX IF NOT EXISTS submission_account_problem ON submissions(account_id,problem_id)")
        from .catalog_migration import migrate_publications, protect_records
        migrate_publications(db)
        protect_records(db)
        db.execute("CREATE INDEX IF NOT EXISTS submission_public_latest ON submissions(created_at DESC, id DESC)")
        db.execute("CREATE INDEX IF NOT EXISTS submission_public_handle ON submissions(author_handle, created_at DESC, id DESC)")
        db.commit()
        init_community(db)
        init_groups(db)
        init_workbooks(db)
        init_updates(db)
