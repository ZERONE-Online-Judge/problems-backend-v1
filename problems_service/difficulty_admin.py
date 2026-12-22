"""Read-only tier reports. A response is counted only in its latest state."""
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

from .difficulty import grade, level_of, store


@contextmanager
def report_db(db):
    main = Path(db.execute("PRAGMA database_list").fetchone()["file"]).as_uri()
    with store() as conn:
        conn.execute("ATTACH DATABASE ? AS catalog", (main + "?mode=ro",))
        conn.execute("PRAGMA query_only=ON")
        conn.create_function("tier_level", 1, level_of, deterministic=True)
        yield conn


# Only inspect statement JSON when no independent assignment has been made.
REPORT = """
WITH counts AS (
    SELECT problem_id, COUNT(target) AS votes, MAX(submitted_at) AS last_at,
           SUM(state='skipped') AS skipped, SUM(state='withdrawn') AS withdrawn,
           SUM(target<baseline) AS easier, SUM(target=baseline) AS same,
           SUM(target>baseline) AS harder, SUM(target IS NOT NULL AND baseline IS NULL) AS direct,
           ROUND(AVG(target),2) AS average
    FROM tier_votes GROUP BY problem_id
), items AS (
    SELECT p.id,p.title,COALESCE(p.revision_number,1) AS revision,
           COALESCE(a.level,tier_level(json_extract(p.document,'$.difficulty'))) AS level,
           COALESCE(a.provisional,json_type(p.document,'$.difficulty_provisional') IS 'true') AS provisional,
           a.basis,a.relation,a.boj,a.assigned_at,a.seed_revision,
           COALESCE(c.votes,0) AS votes,COALESCE(c.skipped,0) AS skipped,
           COALESCE(c.withdrawn,0) AS withdrawn,COALESCE(c.easier,0) AS easier,
           COALESCE(c.same,0) AS same,COALESCE(c.harder,0) AS harder,COALESCE(c.direct,0) AS direct,
           c.average,c.last_at
    FROM catalog.publications p
    LEFT JOIN tier_assignments a ON a.problem_id=p.id
    LEFT JOIN counts c ON c.problem_id=p.id
    WHERE p.status='approved'
)
"""


def item(row):
    return {**dict(row), "id": str(row["id"]), "grade": grade(row["level"]),
            "provisional": bool(row["provisional"])}


def listing(db, q, state, response, order, limit, offset):
    filters = ["1"]
    args = []
    q = q.strip()
    if q:
        filters.append("(CAST(id AS TEXT)=? OR instr(lower(title),lower(?))>0)")
        args.extend([q.lstrip("0"), q])
    if state != "all":
        filters.append({"confirmed": "level IS NOT NULL AND provisional=0",
                        "provisional": "level IS NOT NULL AND provisional=1",
                        "unrated": "level IS NULL"}[state])
    if response != "all":
        filters.append({"rated": "votes>0", "none": "votes=0"}[response])
    sort = {"id": "id", "votes": "votes DESC,id", "recent": "last_at DESC,id"}[order]
    where = " AND ".join(filters)
    with report_db(db) as conn:
        totals = dict(conn.execute(REPORT + f"""
            SELECT COUNT(*) AS problems, TOTAL(level IS NOT NULL AND provisional=0) AS confirmed,
                   TOTAL(level IS NOT NULL AND provisional=1) AS provisional,
                   TOTAL(level IS NULL) AS unrated, TOTAL(votes) AS votes,
                   TOTAL(votes>0) AS rated, TOTAL(skipped) AS skipped, TOTAL(withdrawn) AS withdrawn,
                   COUNT(*) FILTER (WHERE {where}) AS matched FROM items""", args).fetchone())
        totals["voters"] = conn.execute("""
            SELECT COUNT(DISTINCT account_id) FROM tier_votes v JOIN catalog.publications p
            ON p.id=v.problem_id WHERE p.status='approved' AND v.state='rated'""").fetchone()[0]
        totals["edits"] = conn.execute("""
            SELECT COUNT(*) FROM tier_events e JOIN catalog.publications p
            ON p.id=e.problem_id WHERE p.status='approved' AND e.action='edit'""").fetchone()[0]
        rows = conn.execute(REPORT + f"SELECT * FROM items WHERE {where} ORDER BY {sort} LIMIT ? OFFSET ?",
                            (*args, limit, offset))
        return {"total": totals.pop("matched"), "totals": totals, "items": [item(r) for r in rows]}


def detail(db, pid, limit, offset):
    with report_db(db) as conn:
        row = conn.execute(REPORT + "SELECT * FROM items WHERE id=?", (pid,)).fetchone()
        if not row:
            raise HTTPException(404, "공개 문제를 찾을 수 없습니다.")
        distribution = [{"level": level, "grade": grade(level), "count": count}
                        for level, count in conn.execute("""
            SELECT target,COUNT(*) FROM tier_votes WHERE problem_id=? AND state='rated'
            GROUP BY target ORDER BY target""", (pid,))]
        history = conn.execute("""
            SELECT id,revision,action,baseline,previous,target,created_at FROM tier_events
            WHERE problem_id=? ORDER BY id DESC LIMIT ? OFFSET ?""", (pid,limit,offset))
        total = conn.execute("SELECT COUNT(*) FROM tier_events WHERE problem_id=?", (pid,)).fetchone()[0]
        return {"problem": item(row), "distribution": distribution,
                "events": [dict(r) for r in history], "total": total}
