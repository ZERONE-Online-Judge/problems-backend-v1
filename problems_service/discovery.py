"""Public catalogs and rankings computed from real judged attempts."""

from sqlite3 import Connection
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response

from . import difficulty, publications, solved_ac, sso, statistics, submission_sharing, workbooks
from .auth import ProblemsUser, optional_problems_user
from .db import get_db
from .operator_badges import SERVICE_HANDLE
from .profile_stats import profile_stats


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
    # Handles can change. Only the current owner determines whose solves to show.
    if handle == SERVICE_HANDLE:
        raise HTTPException(404, detail="공개 프로필을 찾을 수 없습니다.")
    account = sso.call("public-profiles/by-handle", {"handle": handle})
    if account.get("handle") != handle or not account.get("account_id") or account.get("suspended"):
        raise HTTPException(404, detail="공개 프로필을 찾을 수 없습니다.")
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
