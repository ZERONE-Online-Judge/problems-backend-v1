"""Read-only, per-execution rejudge comparisons shared by public and admin history."""

from .operator_badges import PUBLIC_AUTHOR_SQL

# A later rejudge archives the result of this execution. Joining by execution ID
# keeps each comparison stable even after the submission has been judged again.
EVENTS = """
    SELECT r.id request_id, r.created_at occurred_at, r.reason, i.execution_id,
           submissions.account_id actor, submissions.author_handle, submissions.problem_id,
           submissions.language, p.title problem_title, x.submission_number,
           i.status rejudge_status, v.number target_revision, old.number previous_revision,
           CASE WHEN single.request_id IS NULL THEN 'bulk' ELSE 'single' END rejudge_scope,
           json_extract(prev.receipt,'$.status') previous_status,
           json_extract(prev.receipt,'$.score') previous_score,
           CASE WHEN submissions.execution_id=i.execution_id THEN submissions.status
                ELSE json_extract(saved.receipt,'$.status') END verdict,
           CASE WHEN i.status='completed' THEN
                CASE WHEN submissions.execution_id=i.execution_id THEN submissions.score
                     ELSE json_extract(saved.receipt,'$.score') END END score
    FROM rejudge_items i JOIN rejudge_requests r ON r.id=i.request_id
    JOIN submissions ON submissions.id=i.submission_id AND submissions.problem_id=r.problem_id
    JOIN publications p ON p.id=r.problem_id
    LEFT JOIN submission_sharing x ON x.submission_id=submissions.id AND x.problem_id=r.problem_id
    JOIN problem_revisions v ON v.id=i.target_revision_id
    LEFT JOIN submission_rejudges single ON single.request_id=r.id
    LEFT JOIN submission_attempts prev ON prev.submission_id=i.submission_id AND prev.rejudge_request_id=r.id
    LEFT JOIN problem_revisions old ON old.id=prev.problem_revision_id
    LEFT JOIN submission_attempts saved ON saved.submission_id=i.submission_id AND saved.execution_id=i.execution_id
"""
PUBLIC = EVENTS + f" WHERE p.status='approved' AND {PUBLIC_AUTHOR_SQL} AND x.submission_number IS NOT NULL"
CHANGED = """rejudge_status='completed' AND previous_status IS NOT NULL AND verdict IS NOT NULL
             AND (previous_status<>verdict OR previous_score IS NOT score)"""


def requests(db, problem_id, limit, offset):
    where = " AND r.problem_id=:problem" if problem_id else ""
    params = {"problem": problem_id, "limit": limit, "offset": offset}
    groups = f"""WITH events AS ({PUBLIC}{where})
        SELECT request_id, problem_id, problem_title, occurred_at, reason, rejudge_scope, target_revision,
               count(*) total, count(*) FILTER (WHERE {CHANGED}) changed,
               count(*) FILTER (WHERE rejudge_status IN ('waiting','running')) pending,
               count(*) FILTER (WHERE rejudge_status='failed') failed,
               count(*) FILTER (WHERE rejudge_status='skipped') skipped
        FROM events GROUP BY request_id"""
    rows = db.execute(groups + " ORDER BY occurred_at DESC,request_id DESC LIMIT :limit OFFSET :offset", params)
    items = [dict(row) for row in rows]
    total = db.execute(f"SELECT count(DISTINCT request_id) FROM ({PUBLIC}{where})", params).fetchone()[0]
    return {"items": items, "total": total}


def results(db, request_id, changed_only, limit, offset):
    params = {"request": request_id, "limit": limit, "offset": offset}
    events = f"WITH events AS ({PUBLIC} AND r.id=:request)"
    where = f" WHERE {CHANGED}" if changed_only else ""
    rows = db.execute(events + f"""
        SELECT submission_number, author_handle, language, previous_revision, previous_status,
               previous_score, verdict, score, rejudge_status, ({CHANGED}) changed
        FROM events {where} ORDER BY changed DESC,submission_number DESC LIMIT :limit OFFSET :offset""", params)
    items = [dict(row) for row in rows]
    total = db.execute(events + " SELECT count(*) FROM events" + where, params).fetchone()[0]
    return {"items": items, "total": total}
