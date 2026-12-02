"""Public discussions and their moderation on the Problems database."""

from sqlite3 import Connection, Row
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, StringConstraints

from .auth import ProblemsUser, optional_problems_user, require_problems_user
from .db import get_db, now

router = APIRouter(prefix="/community", tags=["community"])

SCHEMA = """
CREATE TABLE IF NOT EXISTS community_posts (
    post_id TEXT PRIMARY KEY,
    author_account_id TEXT NOT NULL,
    author_handle TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN ('general', 'question')),
    problem_id INTEGER REFERENCES publications(id),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS community_posts_recent
    ON community_posts(created_at DESC, post_id DESC);
CREATE INDEX IF NOT EXISTS community_posts_category_recent
    ON community_posts(category, created_at DESC, post_id DESC);
CREATE INDEX IF NOT EXISTS community_posts_problem_recent
    ON community_posts(problem_id, created_at DESC, post_id DESC);
CREATE TABLE IF NOT EXISTS community_comments (
    comment_id TEXT PRIMARY KEY,
    post_id TEXT NOT NULL REFERENCES community_posts(post_id) ON DELETE CASCADE,
    author_account_id TEXT NOT NULL,
    author_handle TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS community_comments_thread
    ON community_comments(post_id, created_at, comment_id);
"""

Db = Annotated[Connection, Depends(get_db)]
Viewer = Annotated[ProblemsUser | None, Depends(optional_problems_user)]
Member = Annotated[ProblemsUser, Depends(require_problems_user)]
Category = Literal["general", "question"]
ProblemId = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]*$", max_length=18)]


class NewPost(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10000)]
    category: Category
    problem_id: ProblemId | None = None


class NewComment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


def init_community(connection: Connection) -> None:
    connection.executescript(SCHEMA)


def _can_delete(row: Row, account: ProblemsUser | None) -> bool:
    return bool(account and account.handle and (
        account.is_service_master or row["author_account_id"] == account.account_id
    ))


def _post(row: Row, account: ProblemsUser | None) -> dict:
    return {
        "post_id": row["post_id"],
        "author_handle": row["author_handle"],
        "title": row["title"],
        "body": row["body"],
        "category": row["category"],
        "problem_id": str(row["problem_id"]) if row["problem_id"] is not None else None,
        "problem_title": row["problem_title"],
        "created_at": row["created_at"],
        "comment_count": row["comment_count"],
        "can_delete": _can_delete(row, account),
    }


def _comment(row: Row, account: ProblemsUser | None) -> dict:
    return {
        "comment_id": row["comment_id"],
        "author_handle": row["author_handle"],
        "body": row["body"],
        "created_at": row["created_at"],
        "can_delete": _can_delete(row, account),
    }


POST_SELECTION = """
SELECT posts.*, linked_problem.title AS problem_title, (
    SELECT count(*) FROM community_comments AS comments WHERE comments.post_id = posts.post_id
) AS comment_count FROM community_posts AS posts
LEFT JOIN publications AS linked_problem
    ON linked_problem.id = posts.problem_id AND linked_problem.status = 'approved'
"""


def _require_post(db: Connection, post_id: str) -> Row:
    row = db.execute(POST_SELECTION + " WHERE posts.post_id = ?", (post_id,)).fetchone()
    if row is None:
        raise HTTPException(404, detail="게시글을 찾을 수 없습니다.")
    return row


@router.get("/posts")
def list_posts(
    db: Db,
    viewer: Viewer,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    category: Category | None = None,
    problem_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    q: Annotated[str, Query(max_length=120)] = "",
):
    db.execute("BEGIN")
    conditions = []
    parameters = []
    if problem_id is not None:
        published = db.execute("SELECT 1 FROM publications WHERE id = ? AND status = 'approved'", (problem_id,)).fetchone()
        if published is None:
            raise HTTPException(404, detail="공개된 문제를 찾을 수 없습니다.")
        conditions.append("posts.problem_id = ?")
        parameters.append(problem_id)
    if category:
        conditions.append("posts.category = ?")
        parameters.append(category)
    if term := q.strip():
        term = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        conditions.append("(posts.title LIKE ? ESCAPE '\\' OR posts.body LIKE ? ESCAPE '\\')")
        parameters.extend([term, term])
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    total = db.execute("SELECT count(*) FROM community_posts AS posts" + where, parameters).fetchone()[0]
    rows = db.execute(
        POST_SELECTION + where + " ORDER BY posts.created_at DESC, posts.post_id DESC LIMIT ? OFFSET ?",
        (*parameters, limit, offset),
    )
    return {
        "items": [_post(row, viewer) for row in rows],
        "total": total,
        "next_offset": offset + limit if offset + limit < total else None,
    }


@router.post("/posts", status_code=201)
def create_post(payload: NewPost, db: Db, account: Member):
    post_id = uuid4().hex
    problem_id = int(payload.problem_id) if payload.problem_id is not None else None
    inserted = db.execute(
        """
        INSERT INTO community_posts(post_id, author_account_id, author_handle, title, body, category, problem_id, created_at)
        SELECT ?, ?, ?, ?, ?, ?, ?, ?
        WHERE ? IS NULL OR EXISTS (SELECT 1 FROM publications WHERE id = ? AND status = 'approved')
        """,
        (post_id, account.account_id, account.handle, payload.title, payload.body,
         payload.category, problem_id, now(), problem_id, problem_id),
    )
    if not inserted.rowcount:
        raise HTTPException(404, detail="공개된 문제를 찾을 수 없습니다.")
    return _post(_require_post(db, post_id), account)


@router.get("/posts/{post_id}")
def get_post(
    post_id: str,
    db: Db,
    viewer: Viewer,
    comment_limit: Annotated[int, Query(ge=1, le=100)] = 100,
    comment_offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
):
    post = _require_post(db, post_id)
    rows = db.execute(
        """
        SELECT * FROM community_comments WHERE post_id = ?
        ORDER BY created_at, comment_id LIMIT ? OFFSET ?
        """,
        (post_id, comment_limit, comment_offset),
    )
    next_offset = comment_offset + comment_limit
    comments_total = post["comment_count"]
    return {
        "post": _post(post, viewer),
        "comments": [_comment(row, viewer) for row in rows],
        "comments_total": comments_total,
        "comments_next_offset": next_offset if next_offset < comments_total else None,
    }


@router.post("/posts/{post_id}/comments", status_code=201)
def create_comment(post_id: str, payload: NewComment, db: Db, account: Member):
    comment_id = uuid4().hex
    inserted = db.execute(
        """
        INSERT INTO community_comments(comment_id, post_id, author_account_id, author_handle, body, created_at)
        SELECT ?, post_id, ?, ?, ?, ? FROM community_posts WHERE post_id = ?
        """,
        (comment_id, account.account_id, account.handle, payload.body, now(), post_id),
    )
    if not inserted.rowcount:
        raise HTTPException(404, detail="게시글을 찾을 수 없습니다.")
    row = db.execute("SELECT * FROM community_comments WHERE comment_id = ?", (comment_id,)).fetchone()
    return _comment(row, account)


@router.delete("/posts/{post_id}")
def delete_post(post_id: str, db: Db, account: Member):
    deleted = db.execute(
        "DELETE FROM community_posts WHERE post_id = ? AND (author_account_id = ? OR ?)",
        (post_id, account.account_id, account.is_service_master),
    )
    if not deleted.rowcount:
        _require_post(db, post_id)
        raise HTTPException(403, detail="게시글을 삭제할 권한이 없습니다.")
    return {"deleted": True}


@router.delete("/posts/{post_id}/comments/{comment_id}")
def delete_comment(post_id: str, comment_id: str, db: Db, account: Member):
    deleted = db.execute(
        "DELETE FROM community_comments WHERE post_id = ? AND comment_id = ? AND (author_account_id = ? OR ?)",
        (post_id, comment_id, account.account_id, account.is_service_master),
    )
    if not deleted.rowcount:
        row = db.execute("SELECT comment_id FROM community_comments WHERE post_id = ? AND comment_id = ?", (post_id, comment_id)).fetchone()
        if row is None:
            raise HTTPException(404, detail="댓글을 찾을 수 없습니다.")
        raise HTTPException(403, detail="댓글을 삭제할 권한이 없습니다.")
    return {"deleted": True}
