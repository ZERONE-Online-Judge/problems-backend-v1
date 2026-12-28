"""Public catalogs and rankings computed from real judged attempts."""

from sqlite3 import Connection
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response

from . import difficulty, publications, solved_ac, sso, statistics, submission_sharing, workbooks
from .auth import ProblemsUser, optional_problems_user
from .db import get_db
from .operator_badges import SERVICE_HANDLE
from .profile_stats import profile_stats
from .user_rating import SOLVED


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
            key: publications.page_views(db, rows, stats=stats, progress=progress)
            for key, rows in problems.items()
        },
        "popular_workbooks": workbooks.popular_public(db, period, limit),
    }
    difficulty.apply_assignments([item for key in problems for item in result[key]])
    return result


def public_account(handle):
    # Handles can change. Only the current owner determines whose solves to show.
    if handle == SERVICE_HANDLE:
        raise HTTPException(404, detail="공개 프로필을 찾을 수 없습니다.")
    account = sso.call("public-profiles/by-handle", {"handle": handle})
    if account.get("handle") != handle or not account.get("account_id") or account.get("suspended"):
        raise HTTPException(404, detail="공개 프로필을 찾을 수 없습니다.")
    return account


@router.get("/public/problems/random")
def random_problems(
    db: Annotated[Connection, Depends(get_db)], response: Response,
    count: Annotated[int, Query(ge=1, le=1000)] = 1,
    min_tier: Annotated[int | None, Query(ge=1, le=difficulty.MAX_LEVEL)] = None,
    max_tier: Annotated[int | None, Query(ge=1, le=difficulty.MAX_LEVEL)] = None,
    include_tags: Annotated[str, Query(max_length=800)] = "",
    exclude_tags: Annotated[str, Query(max_length=800)] = "",
    topic: publications.Topic = "",
    tag_mode: Literal["all", "any"] = "all",
    handle: Annotated[str | None, Query(pattern=r"^[a-z0-9_.]{4,16}$")] = None,
    status: Literal["solved", "unsolved"] | None = None,
    q: Annotated[str, Query(max_length=120)] = "",
):
    response.headers["Cache-Control"] = "no-store"
    if status and not handle:
        raise HTTPException(422, "풀이 여부를 지정하려면 ZOJ 아이디를 입력해 주세요.")
    account = public_account(handle) if handle else None
    where, params, tier_join, _ = publications.catalog_scope(
        db, None, "", q, include_tags, tag_mode, min_tier, max_tier, topic=topic, exclude=exclude_tags)
    if account:
        operator = "IN" if status == "solved" else "NOT IN"
        where += f""" AND p.id {operator} (
            SELECT s.problem_id FROM submissions s WHERE s.account_id=? AND {SOLVED}
        )"""
        params += (account["account_id"],)

    # Sample unique public IDs across the entire result, then load only the selected summaries.
    rows = db.execute(f"""
        WITH sample AS MATERIALIZED (
            SELECT p.id, COUNT(*) OVER () AS total, RANDOM() AS draw
            FROM publications p{tier_join} WHERE p.status='approved'{where}
            ORDER BY draw LIMIT ?
        )
        SELECT {publications.SUMMARY_COLUMNS}, sample.total FROM sample
        JOIN publications p ON p.id=sample.id ORDER BY sample.draw
    """, (*params, count)).fetchall()
    return {"items": publications.summaries(db, rows), "total": rows[0]["total"] if rows else 0}


@router.get("/public/profiles/{handle}")
def public_profile(
    handle: Annotated[str, Path(pattern=r"^[a-z0-9_.]{4,16}$")],
    db: Annotated[Connection, Depends(get_db)],
    response: Response,
    limit: Annotated[int, Query(ge=1, le=1000)] = 20,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
    unsolved_offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
    problems_only: bool = False,
):
    account = public_account(handle)
    owner = account["account_id"]
    db.execute("BEGIN")
    response.headers["Cache-Control"] = "no-store"
    partner = {} if problems_only else solved_ac.public_profile(owner)
    return {
        "handle": handle,
        "banner_url": account.get("banner_url"),
        "avatar_url": account.get("avatar_url"),
        "avatar_emoji": account.get("avatar_emoji"),
        **({"status_message": account["status_message"]} if account.get("status_message") else {}),
        "service_admin": bool(account.get("service_admin")),
        **partner,
        **profile_stats(db, owner, limit, offset, unsolved_offset, problems_only, linked=bool(partner)),
    }
