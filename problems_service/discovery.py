"""Public catalogs and rankings computed from real judged attempts."""

from sqlite3 import Connection
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response

from . import difficulty, publications, sso, statistics, submission_sharing, workbooks
from .auth import ProblemsUser, optional_problems_user
from .db import get_db


router = APIRouter()


@router.get("/discovery")
def discover(
    db: Annotated[Connection, Depends(get_db)],
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    limit: Annotated[int, Query(ge=1, le=20)] = 6,
    viewer: Annotated[ProblemsUser | None, Depends(optional_problems_user)] = None,
):
    period = statistics.window(days)
    db.execute("BEGIN")
    problems = {
        key: publications.catalog_rows(db, sort=sort, period=period, limit=limit, ranked_only=True)
        for key, sort in (("latest_problems", "latest"), ("popular_problems", "popular"), ("most_missed_problems", "most_missed"))
    }
    ids = sorted({row["id"] for rows in problems.values() for row in rows})
    stats = statistics.problem_statistics(db, ids)
    progress = submission_sharing.personal_progress(db, ids, viewer)
    result = {
        "window_days": days,
        "window_start": period[0],
        "window_end": period[1],
        **{
            key: [publications.view(row, stats=stats.get(row["id"]), progress=progress.get(row["id"])) for row in rows]
            for key, rows in problems.items()
        },
        "popular_workbooks": workbooks.popular_public(db, period, limit),
    }
    difficulty.apply_assignments([item for key in problems for item in result[key]])
    return result


@router.get("/public/profiles/{handle}")
def public_profile(
    handle: Annotated[str, Path(pattern=r"^[a-z0-9_.]{4,16}$")],
    db: Annotated[Connection, Depends(get_db)],
    response: Response,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    # Handles can change. Only the current owner determines whose solves to show.
    account = sso.call("accounts/by-handle", {"handle": handle})
    if account.get("handle") != handle or not account.get("account_id") or account.get("suspended"):
        raise HTTPException(404, detail="공개 프로필을 찾을 수 없습니다.")
    owner = account["account_id"]
    db.execute("BEGIN")
    stats = db.execute("""
        WITH totals AS (
            SELECT s.account_id, COUNT(DISTINCT s.problem_id) AS solved
            FROM submissions s JOIN publications p ON p.id=s.problem_id
            WHERE p.status='approved' AND s.status='accepted'
            GROUP BY s.account_id
        ), ranked AS (
            SELECT account_id, solved, RANK() OVER (ORDER BY solved DESC) AS position FROM totals
        )
        SELECT solved, position FROM ranked WHERE account_id=?
    """, (owner,)).fetchone()
    problems = db.execute("""
        SELECT p.id, p.title, json_extract(p.document, '$.difficulty') AS difficulty,
               json_type(p.document, '$.difficulty_provisional') AS provisional_type
        FROM publications p
        JOIN (
            SELECT problem_id, MIN(created_at) AS solved_at FROM submissions
            WHERE account_id=? AND status='accepted'
            GROUP BY problem_id
        ) s ON s.problem_id=p.id
        WHERE p.status='approved'
        ORDER BY s.solved_at DESC, p.id DESC LIMIT ? OFFSET ?
    """, (owner, limit, offset)).fetchall() if stats else []
    response.headers["Cache-Control"] = "no-store"
    return {
        "handle": handle,
        "avatar_url": account.get("avatar_url"),
        "avatar_emoji": account.get("avatar_emoji"),
        "service_admin": bool(account.get("is_service_master") or account.get("can_access_admin")),
        "solved_count": stats["solved"] if stats else 0,
        "rank": stats["position"] if stats else None,
        "problems": difficulty.apply_assignments([
            {"id": str(row["id"]), "title": row["title"],
             **publications.difficulty_fields(row["difficulty"], row["provisional_type"] == "true")}
            for row in problems
        ]),
    }
