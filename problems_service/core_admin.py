"""Problems operations routed through the Core service master console."""

import hmac
import shutil
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from . import admin_history, community_reports, judge_inspection, publications
from .archive_storage import archive_directory
from .auth import ProblemsUser
from .config import settings


bearer = HTTPBearer(auto_error=False)


def require_core_admin(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
):
    secret = settings.core_admin_token.get_secret_value() if settings.core_admin_token else ""
    if len(secret) < 32:
        raise HTTPException(503, "Core admin bridge is not configured")
    if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), secret.encode()):
        raise HTTPException(401, "Core admin credentials are required")


router = APIRouter(
    prefix="/internal/core-admin", include_in_schema=False,
    dependencies=[Depends(require_core_admin)],
)

router.include_router(judge_inspection.router)
router.include_router(admin_history.router)
router.include_router(community_reports.router)


class JudgeActorQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_ids: list[Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]] = Field(max_length=40)


@router.post("/judge-actors")
def judge_actors(body: JudgeActorQuery, db: publications.Db):
    ids = set(body.job_ids)
    if not ids:
        return {"data": {"submissions": {}}}
    rows = db.execute(
        f"""SELECT id, account_id FROM submissions WHERE id IN ({','.join('?' for _ in ids)})
            UNION ALL SELECT batch.operation_id AS id, COALESCE(submissions.execution_actor_id,submissions.account_id) AS account_id
            FROM submission_batch_runs AS batch JOIN submissions ON submissions.id=batch.submission_id
            WHERE batch.operation_id IN ({','.join('?' for _ in ids)})
            UNION ALL SELECT batch.operation_id AS id,attempt.actor_id AS account_id
            FROM submission_attempt_batches AS batch JOIN submission_attempts AS attempt ON attempt.id=batch.attempt_id
            JOIN submissions ON submissions.id=attempt.submission_id
            WHERE batch.operation_id IN ({','.join('?' for _ in ids)})""",
        (*ids, *ids, *ids),
    )
    return {"data": {"submissions": {
        row["id"]: {"kind": "person", "account_id": row["account_id"]} for row in rows
    }}}


def activity(db, table, timestamp, start, days):
    # Table and timestamp names are fixed by the endpoint. Bound only values.
    counts = dict(db.execute(
        f"SELECT substr({timestamp}, 1, 10), count(*) FROM {table} "
        f"WHERE {timestamp} >= ? AND {timestamp} < ? GROUP BY 1",
        (start.isoformat(), (start + timedelta(days=days)).isoformat()),
    ))
    dates = ((start.date() + timedelta(days=offset)).isoformat() for offset in range(days))
    return [{"date": date, "count": counts.get(date, 0)} for date in dates]


def storage():
    result = {}
    for key, directory in (("data_disk", lambda: settings.data_dir), ("archive_disk", archive_directory)):
        try:
            path = directory()
            if key == "archive_disk" and path.stat().st_dev == settings.data_dir.stat().st_dev:
                continue
            usage = shutil.disk_usage(path)
            result[key] = {"total": usage.total, "used": usage.used, "free": usage.free}
        except (OSError, RuntimeError):
            continue
    return result


@router.get("/overview")
def overview(db: publications.Db, days: Annotated[int, Query(ge=1, le=31)] = 14):
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)

    def grouped(table, column):
        return dict(db.execute(f"SELECT {column}, count(*) FROM {table} GROUP BY 1 ORDER BY 1"))

    publication_status = grouped("publications", "status")
    submission_status = grouped("submissions", "status")
    workbook_visibility = grouped("workbooks", "visibility")
    post_category = grouped("community_posts", "category")
    summary = {
        "problems": publication_status.get("approved", 0),
        "review_requests": sum(publication_status.values()),
        "pending_reviews": publication_status.get("pending", 0),
        "submissions": sum(submission_status.values()),
        "queued_submissions": sum(submission_status.get(status, 0) for status in ("waiting", "preparing", "judging")),
        "workbooks": sum(workbook_visibility.values()),
        "community_posts": sum(post_category.values()),
        "community_comments": db.execute("SELECT count(*) FROM community_comments").fetchone()[0],
    }
    breakdowns = {
        "publication_status": publication_status,
        "submission_status": submission_status,
        "submission_language": grouped("submissions", "language"),
        "workbook_visibility": workbook_visibility,
        "community_post_category": post_category,
    }
    series = {
        "review_requests": activity(db, "publications", "requested_at", start, days),
        "submissions": activity(db, "submissions", "created_at", start, days),
        "community_posts": activity(db, "community_posts", "created_at", start, days),
    }
    recent = {
        "review_requests": [
            {"id": str(ident), "title": title, "status": status, "at": at}
            for ident, title, status, at in db.execute(
                "SELECT id, title, status, requested_at FROM publications ORDER BY id DESC LIMIT 12"
            )
        ],
    }
    return {"data": {"service": "problems", "storage": storage(), "generated_at": now.isoformat(), "window_days": days,
                     "summary": summary, "breakdowns": breakdowns, "series": series, "recent": recent}}


@router.get("/reviews")
def reviews(
    db: publications.Db,
    status: Literal["pending", "approved", "rejected"] = "pending",
    limit: Annotated[int, Query(ge=1, le=30)] = 15,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    db.execute("BEGIN")
    rows = db.execute(
        f"""SELECT {publications.SUMMARY_COLUMNS}, p.source_revision,p.review_note
            FROM publications p WHERE status=? ORDER BY id DESC LIMIT ? OFFSET ?""", (status, limit, offset)
    ).fetchall()
    total = db.execute("SELECT count(*) FROM publications WHERE status=?", (status,)).fetchone()[0]
    return {"data": {"items": publications.page_views(db, rows, review=True), "total": total}}


@router.get("/reviews/{problem_id}")
def review_detail(problem_id: publications.ProblemId, db: publications.Db):
    return {"data": publications.view(publications.find_problem(db, problem_id, reviewed=True), db=db, full=True, review=True)}


@router.post("/reviews/{problem_id}")
def review_decision(
    problem_id: publications.ProblemId, body: publications.Decision, db: publications.Db,
    actor: Annotated[str, Header(alias="X-Core-Admin-Actor", pattern=r"^[A-Za-z0-9_-]{1,64}$")],
):
    # Core sets this header from the authenticated session on the server. The
    # existing review operation writes that actor to the decision record.
    reviewer = ProblemsUser(account_id=actor, is_service_master=True)
    return {"data": publications.review_decision(problem_id, body, db, reviewer)}
