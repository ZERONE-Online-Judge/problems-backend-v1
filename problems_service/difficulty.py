"""Resolve public tiers without changing the original assignments."""
import json
import logging
import sqlite3
from contextlib import closing, contextmanager

from fastapi import HTTPException

from .config import settings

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


def catalog_tiers(db, *, report=False):
    """Use one effective level and badge for sorting, profiles and admin reports."""
    from . import solved_metadata
    db.create_function("tier_level", 1, level_of, deterministic=True)
    level = "tier_level(json_extract(p.document,'$.difficulty'))"
    provisional = "json_type(p.document,'$.difficulty_provisional') IS 'true'"
    join = ""
    if report or path().is_file():
        db.execute("PRAGMA query_only=ON")
        if not report:
            db.execute("ATTACH DATABASE ? AS ratings", (str(path()),))
        source = "tier_assignments" if report else "ratings.tier_assignments"
        join = f" LEFT JOIN {source} AS rating ON rating.problem_id=p.id"
        level = f"COALESCE(rating.level,{level})"
        provisional = f"COALESCE(rating.provisional,{provisional})"
    if solved_metadata.available():
        db.execute("PRAGMA query_only=ON")
        db.execute("ATTACH DATABASE ? AS partner", (str(solved_metadata.path()),))
        scope = "1"
        if settings.solved_problem_ids != "all":
            db.create_function("in_solved_scope", 1, settings.allows_solved_problem, deterministic=True)
            scope = "in_solved_scope(p.id)"
        join += f""" LEFT JOIN partner.mapped_problems AS official
                     ON official.number=p.id AND official.level BETWEEN 1 AND 30 AND {scope}"""
        provisional = f"""CASE WHEN official.level IS NOT NULL THEN 0
                            WHEN {scope} AND {level} IS NOT NULL THEN 1 ELSE {provisional} END"""
        level = f"COALESCE(official.level,{level})"
    return join, level, provisional


def apply_assignments(items, key="id"):
    """Batch both lookups, including submissions and discovery cards."""
    if not items:
        return items
    from . import solved_metadata
    ids = list({int(item[key]) for item in items})
    assignments = {}
    if path().is_file():
        try:
            with store() as db:
                rows = db.execute("""SELECT problem_id,level,provisional FROM tier_assignments
                                    WHERE problem_id IN (SELECT value FROM json_each(?))""", (json.dumps(ids),))
                assignments = {pid: (level, provisional) for pid, level, provisional in rows}
        except HTTPException:
            logging.getLogger(__name__).exception("Tier assignments unavailable")
    confirmed = {row.number: row.level for row in solved_metadata.rows(ids) if row.level and 1 <= row.level <= 30}
    assignments.update((pid, (level, False)) for pid, level in confirmed.items())
    partnered = solved_metadata.available()
    for item in items:
        number = int(item[key])
        row = assignments.get(number)
        if row:
            item["difficulty"] = grade(row[0])
        if partnered and settings.allows_solved_problem(number) and item.get("difficulty"):
            provisional = number not in confirmed
        elif row:
            provisional = row[1]
        else:
            continue
        if provisional:
            item["difficulty_provisional"] = True
        else:
            item.pop("difficulty_provisional", None)
    return items


def add_detail(db, row, problem, viewer):
    apply_assignments([problem])
    if not (problem["has_solved"] and viewer and viewer.handle):
        return
    # Identify the viewer's first full solve using the scoring rules at submission time.
    from .submission_sharing import accepted_submission
    attempts = db.execute("""SELECT s.id,s.status,s.score,r.judge_spec AS pinned_judge_spec
        FROM submissions s LEFT JOIN problem_revisions r
        ON r.id=s.problem_revision_id AND r.problem_id=s.problem_id
        WHERE s.problem_id=? AND s.account_id=? AND (s.status='accepted' OR s.score IS NOT NULL)
        ORDER BY s.created_at,s.id""", (row["id"], viewer.account_id))
    problem["first_solved_submission_id"] = next((s["id"] for s in attempts if accepted_submission(s)), None)
    if viewer.account_id in (row["author_id"], row["reviewer_id"]):
        return
    from .solved_ac import contribution_destination
    try:
        destination = contribution_destination(viewer.account_id, row["id"], check=True)
    except sqlite3.Error:
        logging.getLogger(__name__).warning("Partner state unavailable")
        return
    if destination is not None:
        problem["solved_contribution"] = destination
