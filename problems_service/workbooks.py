"""User-curated collections of approved Problems publications."""

from collections import Counter
from sqlite3 import Connection, Row
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from .user_rating import tiered, with_tier
from .operator_badges import badge
from . import groups, statistics, submission_sharing
from .auth import ProblemsUser, optional_problems_user, require_problems_user, require_reviewer
from .db import get_db, now
from .publications import SUMMARY_COLUMNS, summaries as problem_summaries


router = APIRouter(tags=["workbooks"])
SCHEMA = """
CREATE TABLE IF NOT EXISTS workbooks (
    id TEXT PRIMARY KEY,
    author_account_id TEXT NOT NULL,
    author_handle TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    visibility TEXT NOT NULL CHECK(visibility IN ('public', 'private')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    group_id TEXT REFERENCES study_groups(id)
);
CREATE TABLE IF NOT EXISTS workbook_steps (
    step INTEGER PRIMARY KEY CHECK(step > 0),
    chapter TEXT NOT NULL,
    workbook_id TEXT NOT NULL UNIQUE REFERENCES workbooks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS workbooks_visibility_recent
    ON workbooks(visibility, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS workbooks_author_recent
    ON workbooks(author_account_id, updated_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS workbook_problems (
    workbook_id TEXT NOT NULL REFERENCES workbooks(id) ON DELETE CASCADE,
    problem_id INTEGER NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK(position >= 0),
    PRIMARY KEY (workbook_id, problem_id),
    UNIQUE (workbook_id, position)
);
CREATE INDEX IF NOT EXISTS workbook_problems_by_publication
    ON workbook_problems(problem_id);
CREATE TABLE IF NOT EXISTS workbook_favorites (
    workbook_id TEXT NOT NULL REFERENCES workbooks(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (workbook_id, account_id)
);
CREATE INDEX IF NOT EXISTS workbook_favorites_account ON workbook_favorites(account_id, workbook_id);
CREATE TABLE IF NOT EXISTS workbook_reports (
    id TEXT PRIMARY KEY,
    workbook_id TEXT NOT NULL,
    workbook_title TEXT NOT NULL,
    reporter_account_id TEXT NOT NULL,
    reporter_handle TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (workbook_id, reporter_account_id)
);
CREATE INDEX IF NOT EXISTS workbook_reports_recent ON workbook_reports(created_at DESC, id DESC);
"""

Db = Annotated[Connection, Depends(get_db)]
Viewer = Annotated[ProblemsUser | None, Depends(optional_problems_user)]
Member = Annotated[ProblemsUser, Depends(require_problems_user)]
Reviewer = Annotated[ProblemsUser, Depends(require_reviewer)]
WorkbookId = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
ProblemId = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,18}$")]
Visibility = Literal["public", "private"]
Scope = Literal["public", "mine", "favorites"]
Sort = Literal["recent", "popular"]


class WorkbookInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    visibility: Visibility
    problem_ids: list[ProblemId] = Field(min_length=1, max_length=200)
    group_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")

    @field_validator("problem_ids")
    @classmethod
    def valid_ordered_ids(cls, values: list[str]) -> list[str]:
        if any(int(value) > 2**63 - 1 for value in values):
            raise ValueError("문제 번호가 올바르지 않습니다.")
        if len(values) != len(set(values)):
            raise ValueError("같은 문제를 두 번 추가할 수 없습니다.")
        return values


class WorkbookReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


def init_workbooks(db: Connection) -> None:
    db.executescript(SCHEMA)
    if not any(column["name"] == "group_id" for column in db.execute("PRAGMA table_info(workbooks)")):
        db.execute("ALTER TABLE workbooks ADD COLUMN group_id TEXT REFERENCES study_groups(id)")
    db.execute("CREATE INDEX IF NOT EXISTS workbooks_group_recent ON workbooks(group_id, updated_at DESC, id DESC)")


PUBLIC_VISIBILITY = """workbooks.visibility = 'public' AND (
    workbooks.group_id IS NULL OR EXISTS (
        SELECT 1 FROM study_groups WHERE id = workbooks.group_id AND visibility = 'public'
    )
)"""
# Learning steps have a dedicated list. Keep their public detail and explicit favorites accessible.
NOT_STEP = "NOT EXISTS (SELECT 1 FROM workbook_steps WHERE workbook_id = workbooks.id)"
PUBLIC_LISTING = f"{PUBLIC_VISIBILITY} AND {NOT_STEP}"
MINE_LISTING = f"""{NOT_STEP} AND author_account_id = ? AND (
    group_id IS NULL OR EXISTS (
        SELECT 1 FROM study_group_members WHERE group_id = workbooks.group_id AND account_id = ?
    )
)"""
SELECTION = f"""
SELECT workbooks.*,
    {PUBLIC_VISIBILITY} AS is_public,
    CASE WHEN {PUBLIC_VISIBILITY} THEN (
        SELECT count(*) FROM workbook_favorites WHERE workbook_id = workbooks.id
    ) ELSE 0 END AS favorite_count,
    (
    SELECT count(*) FROM workbook_problems
    JOIN publications ON publications.id = workbook_problems.problem_id
    WHERE workbook_problems.workbook_id = workbooks.id AND publications.status = 'approved'
) AS problem_count FROM workbooks
"""


def _is_owner(row: Row, viewer: ProblemsUser | None) -> bool:
    return bool(viewer and viewer.handle and row["author_account_id"] == viewer.account_id)


def _can_edit(db: Connection, row: Row, viewer: ProblemsUser | None) -> bool:
    if row["group_id"]:
        return groups.role_for(db, row["group_id"], viewer) in groups.MANAGERS
    return _is_owner(row, viewer)


def _summary(row: Row, can_edit: bool = False, is_favorite: bool = False) -> dict:
    return {
        "id": row["id"], "title": row["title"], "description": row["description"],
        "visibility": row["visibility"], "author_handle": row["author_handle"],
        **badge(row["author_account_id"], row["author_handle"]),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "problem_count": row["problem_count"], "can_edit": can_edit, "group_id": row["group_id"],
        "is_public": bool(row["is_public"]), "favorite_count": row["favorite_count"], "is_favorite": is_favorite,
    }


def popular_public(db: Connection, period: tuple[str, str], limit: int) -> list[dict]:
    rows = db.execute(
        statistics.RECENT + """, workbook_activity AS (
            SELECT member.workbook_id, SUM(recent.recent_submission_count) AS recent_submission_count
            FROM workbook_problems AS member
            JOIN publications ON publications.id = member.problem_id AND publications.status = 'approved'
            JOIN recent ON recent.problem_id = member.problem_id
            GROUP BY member.workbook_id
        )
        SELECT visible.*, COALESCE(workbook_activity.recent_submission_count, 0) AS recent_submission_count
        FROM (""" + SELECTION + " WHERE " + PUBLIC_LISTING + """) AS visible
        LEFT JOIN workbook_activity ON workbook_activity.workbook_id = visible.id
        WHERE visible.favorite_count > 0 OR workbook_activity.recent_submission_count > 0
        ORDER BY visible.favorite_count DESC, recent_submission_count DESC, visible.updated_at DESC, visible.id DESC
        LIMIT ?
        """,
        (*period, limit),
    )
    return tiered(rows, lambda row: _summary(row) | {"recent_submission_count": row["recent_submission_count"]})


def _favorites(db: Connection, viewer: ProblemsUser | None, rows: list[Row]) -> set[str]:
    ids = [row["id"] for row in rows if row["is_public"]]
    if viewer is None or not viewer.handle or not ids:
        return set()
    placeholders = ", ".join("?" for _ in ids)
    return {row["workbook_id"] for row in db.execute(
        f"SELECT workbook_id FROM workbook_favorites WHERE account_id = ? AND workbook_id IN ({placeholders})",
        (viewer.account_id, *ids),
    )}


def _attach_progress(db, viewer, items):
    if not viewer or not items:
        return
    # A group can have more workbooks than a single catalog page.
    for start in range(0, len(items), 500):
        batch = items[start:start + 500]
        placeholders = ",".join("?" for _ in batch)
        rows = db.execute(f"""
            SELECT wp.workbook_id,wp.problem_id,MAX(s.status='accepted') AS has_ac
            FROM workbook_problems wp
            JOIN publications p ON p.id=wp.problem_id AND p.status='approved'
            JOIN submissions s ON s.problem_id=wp.problem_id AND s.account_id=?
            WHERE wp.workbook_id IN ({placeholders}) AND (s.status='accepted' OR s.score IS NOT NULL)
            GROUP BY wp.workbook_id,wp.problem_id
        """, (viewer.account_id, *(item["id"] for item in batch))).fetchall()
        # A full score on an earlier revision also counts, using that revision's maximum.
        scored = sorted({row["problem_id"] for row in rows if not row["has_ac"]})
        full_scores = set()
        for offset in range(0, len(scored), 500):
            progress = submission_sharing.personal_progress(db, scored[offset:offset + 500], viewer)
            full_scores.update(pid for pid, state in progress.items() if state["has_solved"])
        counts = Counter(row["workbook_id"] for row in rows if row["has_ac"] or row["problem_id"] in full_scores)
        for item in batch:
            item["my_progress"] = {"solved_count": counts.get(item["id"], 0)}


def group_workbooks(db: Connection, group_id: str, role: str | None, viewer: ProblemsUser | None) -> list[dict]:
    where = " WHERE workbooks.group_id = ?"
    if role is None:
        where += " AND workbooks.visibility = 'public'"
    rows = db.execute(SELECTION + where + " ORDER BY updated_at DESC, id DESC", (group_id,))
    favorite_ids = {row["workbook_id"] for row in db.execute(
        "SELECT f.workbook_id FROM workbook_favorites AS f JOIN workbooks AS w ON w.id = f.workbook_id "
        "WHERE f.account_id = ? AND w.group_id = ?", (groups.account_id(viewer), group_id),
    )}
    items = tiered(rows, lambda row: _summary(row, role in groups.MANAGERS, bool(row["is_public"] and row["id"] in favorite_ids)))
    _attach_progress(db, viewer, items)
    return items


def _visible_workbook(db: Connection, workbook_id: str, viewer: ProblemsUser | None) -> Row:
    row = db.execute(SELECTION + " WHERE workbooks.id = ?", (workbook_id,)).fetchone()
    if row is None:
        raise HTTPException(404, detail="문제셋을 찾을 수 없습니다.")
    if row["is_public"]:
        return row
    if row["group_id"]:
        if groups.role_for(db, row["group_id"], viewer):
            return row
    elif _is_owner(row, viewer):
        return row
    raise HTTPException(404, detail="문제셋을 찾을 수 없습니다.")


def _editable_workbook(db: Connection, workbook_id: str, member: ProblemsUser) -> Row:
    row = _visible_workbook(db, workbook_id, member)
    if not _can_edit(db, row, member):
        raise HTTPException(403, detail="문제셋을 수정할 권한이 없습니다.")
    return row


def _my_progress(db: Connection, workbook_id: str, viewer: ProblemsUser, problems: list[dict]) -> dict:
    rows = db.execute(
        f"""
        SELECT wp.problem_id
        FROM workbook_problems AS wp
        JOIN publications AS p ON p.id = wp.problem_id AND p.status = 'approved'
        JOIN submissions AS s ON s.problem_id = wp.problem_id AND s.account_id = ?
        WHERE wp.workbook_id = ? AND s.status IN {statistics.JUDGED_SQL}
        GROUP BY wp.problem_id, wp.position ORDER BY wp.position
        """,
        (viewer.account_id, workbook_id),
    ).fetchall()
    attempted = [str(row["problem_id"]) for row in rows]
    solved = [problem["id"] for problem in problems if problem["has_solved"]]
    return {
        "attempted_count": len(attempted), "solved_count": len(solved),
        "problem_ids_attempted": attempted, "problem_ids_solved": solved,
    }


def _steps(db: Connection) -> list[dict]:
    # Only show public, non-group workbooks with at least one visible problem.
    rows = db.execute("""
        SELECT w.id, st.step, st.chapter, w.title, w.description, COUNT(*) AS problem_count
        FROM workbook_steps st JOIN workbooks w ON w.id = st.workbook_id
        JOIN workbook_problems wp ON wp.workbook_id = w.id
        JOIN publications p ON p.id = wp.problem_id AND p.status = 'approved'
        WHERE w.visibility = 'public' AND w.group_id IS NULL
        GROUP BY st.step ORDER BY st.step
    """)
    return [dict(row) for row in rows]


@router.get("/workbook-steps")
def workbook_steps(db: Db, viewer: Viewer, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    db.execute("BEGIN")
    items = _steps(db)
    _attach_progress(db, viewer, items)
    return {"items": items}


def _step_links(db: Connection, workbook_id: str) -> dict:
    if not db.execute("SELECT 1 FROM workbook_steps WHERE workbook_id = ?", (workbook_id,)).fetchone():
        return {}
    items = _steps(db)
    for index, step in enumerate(items):
        if step["id"] == workbook_id:
            return {"step": step["step"],
                    "previous_step": items[index - 1]["id"] if index else None,
                    "next_step": items[index + 1]["id"] if index + 1 < len(items) else None}
    return {}


def _detail(db: Connection, row: Row, viewer: ProblemsUser | None) -> dict:
    problems = db.execute(
        f"""
        SELECT {SUMMARY_COLUMNS} FROM workbook_problems
        JOIN publications p ON p.id = workbook_problems.problem_id
        WHERE workbook_problems.workbook_id = ? AND p.status = 'approved'
        ORDER BY workbook_problems.position
        """,
        (row["id"],),
    ).fetchall()
    favorites = _favorites(db, viewer, [row])
    has_reported = bool(viewer and viewer.handle and row["is_public"] and db.execute(
        "SELECT 1 FROM workbook_reports WHERE workbook_id = ? AND reporter_account_id = ?",
        (row["id"], viewer.account_id),
    ).fetchone())
    result = {
        **with_tier(_summary(row, _can_edit(db, row, viewer), row["id"] in favorites), row["author_account_id"]),
        **_step_links(db, row["id"]),
        "has_reported": has_reported, "problems": problem_summaries(db, problems, viewer=viewer),
    }
    if viewer and viewer.handle:
        result["my_progress"] = _my_progress(db, row["id"], viewer, result["problems"])
    return result


def _replace_problems(db: Connection, workbook_id: str, ids: list[str]) -> None:
    problem_ids = [int(problem_id) for problem_id in ids]
    placeholders = ", ".join("?" for _ in problem_ids)
    matching = db.execute(
        f"SELECT count(*) FROM publications WHERE status = 'approved' AND id IN ({placeholders})",
        problem_ids,
    ).fetchone()[0]
    if matching != len(problem_ids):
        raise HTTPException(422, detail={
            "code": "workbook_problem_unavailable",
            "message": "공개된 문제만 문제셋에 추가할 수 있습니다.",
        })
    db.execute("DELETE FROM workbook_problems WHERE workbook_id = ?", (workbook_id,))
    db.executemany(
        "INSERT INTO workbook_problems(workbook_id, problem_id, position) VALUES (?, ?, ?)",
        [(workbook_id, problem_id, index) for index, problem_id in enumerate(problem_ids)],
    )


@router.get("/overview")
def overview(db: Db):
    counts = db.execute(
        """
        SELECT (SELECT count(*) FROM publications WHERE status = 'approved') AS problem_count,
               (SELECT count(*) FROM workbooks WHERE """ + PUBLIC_LISTING + ") AS workbook_count"
    ).fetchone()
    return dict(counts)


@router.get("/workbook-count")
def workbook_count(db: Db, viewer: Viewer, response: Response):
    # Match the two list scopes, counting a public workbook by its owner once.
    where = PUBLIC_LISTING
    parameters = ()
    if viewer and viewer.handle:
        where = f"({PUBLIC_LISTING}) OR ({MINE_LISTING})"
        parameters = (viewer.account_id, viewer.account_id)
    response.headers["Cache-Control"] = "private, no-store"
    total = db.execute("SELECT count(*) FROM workbooks WHERE " + where, parameters).fetchone()[0]
    return {"total": total}


@router.get("/workbooks")
def list_workbooks(
    db: Db,
    viewer: Viewer,
    response: Response,
    scope: Scope = "public",
    sort: Sort = "recent",
    q: Annotated[str, Query(max_length=120)] = "",
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    parameters: list[str] = []
    if scope in {"mine", "favorites"}:
        if viewer is None:
            raise HTTPException(401, detail="ZOJ에 로그인해 주세요.")
        member = require_problems_user(viewer)
        if scope == "mine":
            where = " WHERE " + MINE_LISTING
            parameters.extend((member.account_id, member.account_id))
        else:
            where = " WHERE " + PUBLIC_VISIBILITY + """ AND EXISTS (
                SELECT 1 FROM workbook_favorites WHERE workbook_id = workbooks.id AND account_id = ?
            )"""
            parameters.append(member.account_id)
    else:
        where = " WHERE " + PUBLIC_LISTING
    if query := q.strip():
        term = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where += " AND (title LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\')"
        parameters.extend([term, term])

    db.execute("BEGIN")
    total = db.execute("SELECT count(*) FROM workbooks" + where, parameters).fetchone()[0]
    order = "favorite_count DESC, " if sort == "popular" else ""
    rows = db.execute(
        SELECTION + where + f" ORDER BY {order}updated_at DESC, id DESC LIMIT ? OFFSET ?",
        (*parameters, limit, offset),
    ).fetchall()
    response.headers["Cache-Control"] = "no-store"
    favorite_ids = _favorites(db, viewer, rows)
    items = tiered(rows, lambda row: _summary(row, _can_edit(db, row, viewer), row["id"] in favorite_ids))
    _attach_progress(db, viewer, items)
    return {"items": items, "total": total}


class WorkbookCopy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workbook_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    updated_at: str = Field(min_length=1, max_length=64)
    direction: Literal["import", "export"]
    visibility: Visibility = "private"


@router.post("/groups/{group_id}/workbook-copies", status_code=201)
def copy_group_workbook(group_id: groups.GroupId, payload: WorkbookCopy, db: Db, member: Member):
    # Check both endpoints in the same snapshot as the copy. A workbook made
    # private after opening the picker must never be imported from cached IDs.
    db.execute("BEGIN IMMEDIATE")
    if groups.role_for(db, group_id, member) not in groups.MANAGERS:
        raise HTTPException(403, detail="그룹장과 관리자만 문제셋을 가져오거나 내보낼 수 있습니다.")
    source = _visible_workbook(db, payload.workbook_id, member)
    importing = payload.direction == "import"
    if importing:
        if not source["is_public"] or source["group_id"] == group_id:
            raise HTTPException(409, detail="다른 공개 문제셋을 선택해 주세요.")
        if payload.visibility != "private":
            raise HTTPException(422, detail="가져온 문제셋은 그룹 전용으로 저장됩니다.")
    elif source["group_id"] != group_id:
        raise HTTPException(404, detail="그룹 문제셋을 찾을 수 없습니다.")
    if source["updated_at"] != payload.updated_at:
        raise HTTPException(409, detail="문제셋이 수정되었습니다. 새로고침 후 다시 선택해 주세요.")
    ids = [str(row[0]) for row in db.execute(
        "SELECT problem_id FROM workbook_problems WHERE workbook_id = ? ORDER BY position",
        (payload.workbook_id,),
    )]
    if not ids or len(ids) != source["problem_count"]:
        raise HTTPException(409, detail="공개되지 않은 문제가 있거나 문제셋이 비어 있어 복사할 수 없습니다.")
    return _insert_workbook(db, member, WorkbookInput(
        title=source["title"], description=source["description"], problem_ids=ids,
        visibility=payload.visibility, group_id=group_id if importing else None,
    ))


@router.post("/workbooks", status_code=201)
def create_workbook(payload: WorkbookInput, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    return _insert_workbook(db, member, payload)


def insert_workbook_row(db: Connection, member: ProblemsUser, payload: WorkbookInput) -> str:
    workbook_id = uuid4().hex
    date = now()
    if payload.group_id and groups.role_for(db, payload.group_id, member) not in groups.MANAGERS:
        raise HTTPException(403, detail="이 그룹에 문제셋을 추가할 권한이 없습니다.")
    db.execute(
        """
        INSERT INTO workbooks(id, author_account_id, author_handle, title, description, visibility, created_at, updated_at, group_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            workbook_id, member.account_id, member.handle, payload.title, payload.description,
            payload.visibility, date, date, payload.group_id,
        ),
    )
    _replace_problems(db, workbook_id, payload.problem_ids)
    return workbook_id


def _insert_workbook(db: Connection, member: ProblemsUser, payload: WorkbookInput):
    workbook_id = insert_workbook_row(db, member, payload)
    result = _detail(db, _visible_workbook(db, workbook_id, member), member)
    db.commit()
    return result


@router.get("/workbooks/{workbook_id}")
def get_workbook(workbook_id: WorkbookId, db: Db, viewer: Viewer, response: Response):
    db.execute("BEGIN")
    response.headers["Cache-Control"] = "no-store"
    return _detail(db, _visible_workbook(db, workbook_id, viewer), viewer)


@router.put("/workbooks/{workbook_id}")
def update_workbook(workbook_id: WorkbookId, payload: WorkbookInput, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    row = _editable_workbook(db, workbook_id, member)
    if "group_id" in payload.model_fields_set and payload.group_id != row["group_id"]:
        raise HTTPException(422, detail="문제셋이 속한 그룹은 변경할 수 없습니다.")
    _replace_problems(db, workbook_id, payload.problem_ids)
    db.execute(
        "UPDATE workbooks SET title = ?, description = ?, visibility = ?, updated_at = ? WHERE id = ?",
        (payload.title, payload.description, payload.visibility, now(), workbook_id),
    )
    result = _detail(db, _visible_workbook(db, workbook_id, member), member)
    db.commit()
    return result


@router.delete("/workbooks/{workbook_id}", status_code=204)
def delete_workbook(workbook_id: WorkbookId, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    _editable_workbook(db, workbook_id, member)
    db.execute("DELETE FROM workbooks WHERE id = ?", (workbook_id,))
    db.commit()
    return Response(status_code=204)


def _public_workbook(db: Connection, workbook_id: str) -> Row:
    return _visible_workbook(db, workbook_id, None)


@router.put("/workbooks/{workbook_id}/favorite")
@router.delete("/workbooks/{workbook_id}/favorite")
def favorite_workbook(workbook_id: WorkbookId, request: Request, db: Db, member: Member):
    adding = request.method == "PUT"
    db.execute("BEGIN IMMEDIATE")
    _public_workbook(db, workbook_id)
    if adding:
        db.execute(
            "INSERT INTO workbook_favorites (workbook_id, account_id, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(workbook_id, account_id) DO NOTHING", (workbook_id, member.account_id, now()),
        )
    else:
        db.execute("DELETE FROM workbook_favorites WHERE workbook_id = ? AND account_id = ?", (workbook_id, member.account_id))
    count = db.execute("SELECT count(*) FROM workbook_favorites WHERE workbook_id = ?", (workbook_id,)).fetchone()[0]
    return {"is_favorite": adding, "favorite_count": count}


@router.post("/workbooks/{workbook_id}/reports")
def report_workbook(workbook_id: WorkbookId, payload: WorkbookReport, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    row = _public_workbook(db, workbook_id)
    db.execute(
        "INSERT INTO workbook_reports (id, workbook_id, workbook_title, reporter_account_id, reporter_handle, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(workbook_id, reporter_account_id) DO NOTHING",
        (uuid4().hex, workbook_id, row["title"], member.account_id, member.handle, payload.reason, now()),
    )
    return {"reported": True}


@router.get("/review/workbook-reports")
def workbook_reports(
    db: Db, reviewer: Reviewer,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    db.execute("BEGIN")
    count = db.execute("SELECT count(*) FROM workbook_reports").fetchone()[0]
    rows = db.execute(
        "SELECT id, workbook_id, workbook_title, reporter_handle, reason, created_at FROM workbook_reports "
        "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?", (limit, offset),
    )
    return {"items": [dict(row) for row in rows], "total": count}
