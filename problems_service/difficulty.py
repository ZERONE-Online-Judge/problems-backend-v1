"""Public tier assignments and private feedback, separate from judge revisions."""
import json
import logging
import sqlite3
from contextlib import closing, contextmanager

from fastapi import HTTPException

from .config import settings
from .db import now

TIERS = ("브론즈", "실버", "골드", "플래티넘", "다이아", "루비", "마스터")
RANKS = ("V", "IV", "III", "II", "I")
MAX_LEVEL = len(TIERS) * len(RANKS)
ALIASES = dict(zip(("bronze", "silver", "gold", "platinum", "diamond", "ruby", "master"), TIERS))
ALIASES["다이아몬드"] = "다이아"


def grade(level):
    return f"{TIERS[(level-1)//5]} {RANKS[(level-1)%5]}" if level else None


def level_of(value):
    if not isinstance(value, str):
        return None
    parts = value.strip().split()
    if len(parts) != 2:
        return None
    name = ALIASES.get(parts[0].lower(), parts[0])
    rank = parts[1].upper()
    if name not in TIERS:
        return None
    if rank in ('1', '2', '3', '4', '5'):
        rank = RANKS[5-int(rank)]
    return TIERS.index(name)*5 + RANKS.index(rank)+1 if rank in RANKS else None


def path():
    return (settings.data_dir / "difficulty.sqlite3").resolve()


def init_difficulty():
    """Called by the worker, never by a staged HTTP process."""
    path().touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path(), timeout=10)) as db:
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS tier_assignments (
            problem_id INTEGER PRIMARY KEY, seed_revision INTEGER NOT NULL,
            level INTEGER NOT NULL CHECK(level BETWEEN 1 AND 35),
            provisional INTEGER NOT NULL CHECK(provisional IN (0,1)),
            basis TEXT NOT NULL, relation TEXT NOT NULL, boj INTEGER, assigned_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tier_votes (
            problem_id INTEGER NOT NULL, account_id TEXT NOT NULL,
            version INTEGER NOT NULL, revision INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('rated','skipped','withdrawn')),
            target INTEGER CHECK(target BETWEEN 1 AND 35), baseline INTEGER,
            submitted_at TEXT NOT NULL, CHECK((state='rated') = (target IS NOT NULL)),
            PRIMARY KEY(problem_id,account_id)
        );
        CREATE INDEX IF NOT EXISTS tier_vote_owner ON tier_votes(account_id,submitted_at);
        CREATE TABLE IF NOT EXISTS tier_events (
            id INTEGER PRIMARY KEY, problem_id INTEGER NOT NULL,
            revision INTEGER NOT NULL, action TEXT NOT NULL, baseline INTEGER,
            previous INTEGER, target INTEGER, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS tier_event_history ON tier_events(problem_id,id DESC);
        """)


@contextmanager
def store(write=False):
    mode = "rw" if write else "ro"
    try:
        with closing(sqlite3.connect(path().as_uri() + "?mode=" + mode, uri=True, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("BEGIN")
            yield db
    except sqlite3.Error as exc:
        raise HTTPException(503, "난이도 저장소에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.") from exc


def catalog_tiers(db):
    """Resolve the same public ranks before filtering, counting and slicing pages."""
    db.create_function("tier_level", 1, level_of, deterministic=True)
    fallback = "tier_level(json_extract(p.document,'$.difficulty'))"
    if not path().is_file():
        return "", fallback
    # The database connection is request-scoped. An attached snapshot keeps both
    # the count and the page on the same assignment set, even during a new import.
    db.execute("PRAGMA query_only=ON")
    db.execute("ATTACH DATABASE ? AS ratings", (str(path()),))
    return (" LEFT JOIN ratings.tier_assignments AS rating ON rating.problem_id=p.id",
            f"COALESCE(rating.level,{fallback})")


def apply_assignments(items, key="id"):
    """Load each page in one query. Never send seed metadata to public clients."""
    if not items or not path().is_file():
        return items
    ids = list({int(item[key]) for item in items})
    try:
        with store() as db:
            rows = db.execute("""SELECT problem_id,level,provisional FROM tier_assignments
                                WHERE problem_id IN (SELECT value FROM json_each(?))""", (json.dumps(ids),))
            assignments = {r["problem_id"]: r for r in rows}
    except HTTPException:
        # Reading or solving a problem must not depend on an optional rating store.
        logging.getLogger(__name__).exception("Tier assignments unavailable")
        return items
    for item in items:
        row = assignments.get(int(item[key]))
        if row:
            item["difficulty"] = grade(row["level"])
            if row["provisional"]:
                item["difficulty_provisional"] = True
            else:
                item.pop("difficulty_provisional", None)
    return items


def eligible(problem, viewer):
    return viewer and viewer.handle and viewer.account_id not in (problem["author_id"], problem["reviewer_id"])


def my_vote(db, problem_id, account_id):
    row = db.execute("""SELECT version,target,state,submitted_at FROM tier_votes
                        WHERE problem_id=? AND account_id=?""", (problem_id, account_id)).fetchone()
    return dict(row) if row else {"version": 0, "target": None, "state": "new", "submitted_at": None}


def add_detail(db, row, problem, viewer):
    apply_assignments([problem])
    if not (problem["has_solved"] and eligible(row, viewer) and path().is_file()):
        return
    from .solved_ac import contribution_destination
    try:
        destination = contribution_destination(viewer.account_id, row["id"])
    except sqlite3.Error:
        # A missing partner store must not take a problem offline or redirect a vote.
        logging.getLogger(__name__).warning("Partner state unavailable")
        return
    if destination is not None:
        problem["solved_contribution"] = destination
        return
    try:
        with store() as votes:
            vote = my_vote(votes, row["id"], viewer.account_id)
    except HTTPException:
        logging.getLogger(__name__).exception("Feedback unavailable")
        return
    vote["baseline"] = level_of(problem["difficulty"])
    if not vote["version"]:
        # A second accepted submission must never trigger the first-solve prompt.
        from .submission_sharing import accepted_submission
        attempts = db.execute("""SELECT s.id,s.status,s.score,r.judge_spec AS pinned_judge_spec
            FROM submissions s LEFT JOIN problem_revisions r
            ON r.id=s.problem_revision_id AND r.problem_id=s.problem_id
            WHERE s.problem_id=? AND s.account_id=? AND (s.status='accepted' OR s.score IS NOT NULL)
            ORDER BY s.created_at,s.id""", (row["id"], viewer.account_id))
        vote["first_submission_id"] = next((s["id"] for s in attempts if accepted_submission(s)), None)
    problem["difficulty_vote"] = vote


def save(row, viewer, body):
    pid, account = row["id"], viewer.account_id
    from .solved_ac import contribution_destination
    try:
        destination = contribution_destination(account, pid)
    except sqlite3.Error:
        raise HTTPException(503, "계정 연동 상태를 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.") from None
    if destination is not None:
        raise HTTPException(409, "연동된 계정은 solved.ac에서 난이도를 평가해 주세요.")
    with store(write=True) as db:
        old = my_vote(db, pid, account)
        seed = db.execute("SELECT level FROM tier_assignments WHERE problem_id=?", (pid,)).fetchone()
        baseline = seed[0] if seed else level_of(json.loads(row["document"]).get("difficulty"))
        revision = row["revision_number"] or 1
        if old["version"] != body.version or baseline != body.baseline or revision != body.revision:
            raise HTTPException(409, "평가 또는 문제가 변경됐습니다. 최신 상태를 확인해 주세요.")
        if body.action == "skip" and old["state"] != "new":
            raise HTTPException(409, "이미 응답한 문제입니다.")
        if body.action == "withdraw" and old["state"] != "rated":
            raise HTTPException(409, "삭제할 평가가 없습니다.")
        if body.action == "rate" and old["target"] == body.target:
            return {**old, "baseline": baseline}
        state = {"rate": "rated", "skip": "skipped", "withdraw": "withdrawn"}[body.action]
        action = "edit" if old["target"] is not None and body.action == "rate" else body.action
        stamp = now()
        db.execute("""INSERT INTO tier_votes(problem_id,account_id,version,revision,state,target,baseline,submitted_at)
                      VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(problem_id,account_id) DO UPDATE SET
                      version=excluded.version, revision=excluded.revision, state=excluded.state,
                      target=excluded.target, baseline=excluded.baseline, submitted_at=excluded.submitted_at""",
                   (pid, account, body.version+1, revision, state, body.target, baseline, stamp))
        # History is anonymous; only the latest response per account contributes to totals.
        db.execute("""INSERT INTO tier_events(problem_id,revision,action,baseline,previous,target,created_at)
                      VALUES(?,?,?,?,?,?,?)""", (pid, revision, action, baseline, old["target"], body.target, stamp))
        return {**my_vote(db, pid, account), "baseline": baseline}
