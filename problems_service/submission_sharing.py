"""Participant-visible submission metadata without rewriting judge receipts."""

import json
import math

from . import statistics


SHARING_COLUMNS = ("sharing.submission_number,COALESCE(sharing.code_public,0) AS code_public,"
                   "COALESCE(sharing.code_public_only_when_accepted,0) AS code_public_only_when_accepted")
SHARING_JOIN = (" JOIN submission_sharing AS sharing ON sharing.submission_id=submissions.id"
                " AND sharing.problem_id=submissions.problem_id")
ACTIVE = frozenset(("waiting", "preparing", "judging"))


def init_sharing(db):
    """Allocate one immutable sequence in the same write transaction as each submission."""
    columns = {row["name"]: row for row in db.execute("PRAGMA table_info(submission_sharing)")}
    if columns and "code_public_only_when_accepted" not in columns:
        db.execute("""ALTER TABLE submission_sharing ADD COLUMN code_public_only_when_accepted
                      INTEGER NOT NULL DEFAULT 0 CHECK(code_public_only_when_accepted IN (0,1))""")

    # The old schema had a text PK and a per-problem UNIQUE constraint. Rebuild
    # only this metadata, once, under init_db's BEGIN IMMEDIATE. Leave every
    # submission, judge receipt, and source access flag intact.
    migrate = bool(columns) and not columns["submission_number"]["pk"]
    if migrate:
        db.execute("DROP TRIGGER IF EXISTS assign_problem_submission_number")
        db.execute("DROP TRIGGER IF EXISTS submission_problem_number_immutable")
        db.execute("ALTER TABLE submission_sharing RENAME TO local_submission_sharing")

    db.execute("""CREATE TABLE IF NOT EXISTS submission_sharing (
        submission_id TEXT NOT NULL UNIQUE REFERENCES submissions(id) ON DELETE CASCADE,
        problem_id INTEGER NOT NULL REFERENCES publications(id),
        submission_number INTEGER PRIMARY KEY AUTOINCREMENT CHECK(submission_number>=1),
        code_public INTEGER NOT NULL DEFAULT 0 CHECK(code_public IN (0,1)),
        code_public_only_when_accepted INTEGER NOT NULL DEFAULT 0 CHECK(code_public_only_when_accepted IN (0,1))
    )""")
    if migrate:
        db.execute("""INSERT INTO submission_sharing(submission_id,problem_id,code_public,code_public_only_when_accepted)
            SELECT s.id,s.problem_id,COALESCE(m.code_public,0),COALESCE(m.code_public_only_when_accepted,0)
            FROM submissions s LEFT JOIN local_submission_sharing m
                ON m.submission_id=s.id AND m.problem_id=s.problem_id
            ORDER BY s.created_at,s.rowid""")
        db.execute("DROP TABLE local_submission_sharing")
        db.execute("DROP TABLE IF EXISTS problem_submission_counters")
    elif not columns:
        db.execute("""INSERT INTO submission_sharing(submission_id,problem_id)
            SELECT id,problem_id FROM submissions ORDER BY created_at,rowid""")

    db.execute("""CREATE INDEX IF NOT EXISTS submission_sharing_problem
                  ON submission_sharing(problem_id, submission_number DESC)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS submission_sharing_identity_insert
        BEFORE INSERT ON submission_sharing WHEN NOT EXISTS (
            SELECT 1 FROM submissions WHERE id=NEW.submission_id AND problem_id=NEW.problem_id)
        BEGIN SELECT RAISE(ABORT,'Submission metadata belongs to another problem'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS submission_sharing_number_immutable
        BEFORE UPDATE ON submission_sharing
        WHEN NEW.submission_id<>OLD.submission_id OR NEW.problem_id<>OLD.problem_id
             OR NEW.submission_number<>OLD.submission_number
        BEGIN SELECT RAISE(ABORT,'Submission numbers are immutable'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS submission_problem_number_immutable
        BEFORE UPDATE OF id,problem_id ON submissions WHEN (NEW.id<>OLD.id OR NEW.problem_id<>OLD.problem_id)
        AND EXISTS(SELECT 1 FROM submission_sharing WHERE submission_id=OLD.id)
        BEGIN SELECT RAISE(ABORT,'Numbered submissions cannot move between problems'); END""")
    # Keep the trigger name so an older application cannot install a second allocator.
    db.execute("""CREATE TRIGGER IF NOT EXISTS assign_problem_submission_number
        AFTER INSERT ON submissions BEGIN
            INSERT INTO submission_sharing(submission_id,problem_id) VALUES(NEW.id,NEW.problem_id);
        END""")


def maximum_score(spec):
    groups = spec.get("subtasks") if isinstance(spec, dict) else None
    if not isinstance(groups, list) or not groups:
        return None
    points = [group.get("points") for group in groups if isinstance(group, dict)]
    if len(points) != len(groups) or any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in points):
        return None
    total = sum(points)
    return total if total > 0 else None


def personal_progress(db, problem_ids, viewer):
    """Aggregate one account per pinned revision, not one Python row per attempt."""
    ids = sorted(set(problem_ids))
    if not ids or viewer is None:
        return {}
    placeholders = ",".join("?" for _ in ids)
    active_sql = "('waiting','preparing','judging')"
    rows = db.execute(f"""SELECT s.problem_id,s.problem_revision_id,COUNT(*) AS attempts,
            MAX(s.status='accepted') AS has_ac,
            SUM(s.status NOT IN {active_sql}) AS completed,
            MAX(s.score) FILTER (WHERE s.status IN {statistics.JUDGED_SQL}) AS best_score,
            CASE WHEN r.id IS NOT NULL AND MAX(s.score) FILTER (WHERE s.status IN {statistics.JUDGED_SQL}) IS NOT NULL
                 THEN r.judge_spec ELSE '{{}}' END AS pinned_judge_spec
        FROM submissions AS s JOIN publications AS p ON p.id=s.problem_id
        LEFT JOIN problem_revisions AS r ON r.id=s.problem_revision_id AND r.problem_id=s.problem_id
        WHERE s.account_id=? AND s.problem_id IN ({placeholders})
        GROUP BY s.problem_id,s.problem_revision_id
        ORDER BY s.problem_id,COALESCE(s.problem_revision_id,0)""",(viewer.account_id,*ids)).fetchall()
    grouped = {identifier: [] for identifier in ids}
    for row in rows:
        grouped[row["problem_id"]].append(row)
    values = {}
    for identifier, groups in grouped.items():
        scored = []
        solved = False
        for group in groups:
            maximum = maximum_score(json.loads(group["pinned_judge_spec"]))
            score = group["best_score"]
            solved = solved or bool(group["has_ac"]) or bool(
                maximum is not None and score is not None and score >= maximum)
            if score is not None:
                scored.append((score,maximum))
        # Keep the actual historical score and its own maximum. Changing a
        # problem's total points must not silently rescale an old receipt.
        best = max(scored,key=lambda item:(item[0],-(item[1] or float('inf')))) if scored else None
        values[identifier] = {
            "my_status": "accepted" if solved else "unsubmitted" if not groups else
                         "pending" if not any(group["completed"] for group in groups) else "wrong_answer",
            "my_score": best[0] if best else None,
            "my_score_max": best[1] if best else None,
            "has_solved": solved,
        }
    return values


def can_manage_sources(viewer):
    return bool(viewer is not None and viewer.can_access_admin and "problems.judge.view" in viewer.permissions)


def submission_maximum(row):
    """Use the submitted revision even if scoring has changed since then."""
    if "pinned_judge_spec" not in row.keys() or row["pinned_judge_spec"] is None:
        return None
    try:
        return maximum_score(json.loads(row["pinned_judge_spec"]))
    except (TypeError, ValueError):
        return None


def accepted_submission(row):
    """Use this submission's final verdict and pinned scoring rules only."""
    if row["status"] == "accepted":
        return True
    if row["status"] not in statistics.JUDGED_VERDICTS:
        return False
    maximum = submission_maximum(row)
    score = row["score"]
    return bool(maximum is not None and score is not None and math.isfinite(score) and score >= maximum)


def source_access(row, viewer, *, solved=False):
    owner = bool(viewer is not None and row["account_id"] == viewer.account_id)
    accepted_only = bool(row["code_public_only_when_accepted"]) if "code_public_only_when_accepted" in row.keys() else False
    public = bool(row["code_public"]) or accepted_only
    if owner:
        allowed, reason = True, "owner"
    elif can_manage_sources(viewer):
        allowed, reason = True, "operator"
    elif viewer is None:
        allowed, reason = False, "sign_in_required"
    elif not public:
        allowed, reason = False, "private"
    elif accepted_only and not accepted_submission(row):
        allowed, reason = False, "accepted_required"
    elif not solved:
        allowed, reason = False, "solve_required"
    else:
        allowed, reason = True, "public"
    return {"code_public": public,"code_public_only_when_accepted":accepted_only,
            "is_own":owner,"can_view_source":allowed,"source_access_reason":reason}
