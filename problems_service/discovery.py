"""Public catalogs and rankings computed from real judged attempts."""

from sqlite3 import Connection
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from . import publications, statistics, workbooks
from .db import get_db


router = APIRouter()


@router.get("/discovery")
def discover(
    db: Annotated[Connection, Depends(get_db)],
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    limit: Annotated[int, Query(ge=1, le=20)] = 6,
):
    period = statistics.window(days)
    db.execute("BEGIN")
    problems = {
        key: publications.catalog_rows(db, sort=sort, period=period, limit=limit, ranked_only=True)
        for key, sort in (("latest_problems", "latest"), ("popular_problems", "popular"), ("most_missed_problems", "most_missed"))
    }
    ids = sorted({row["id"] for rows in problems.values() for row in rows})
    stats = statistics.problem_statistics(db, ids)
    return {
        "window_days": days,
        "window_start": period[0],
        "window_end": period[1],
        **{
            key: [publications.view(row, stats=stats.get(row["id"])) for row in rows]
            for key, rows in problems.items()
        },
        "popular_workbooks": workbooks.popular_public(db, period, limit),
    }
