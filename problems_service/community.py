"""Public discussions and their moderation on the Problems database."""

import time
from sqlite3 import Connection, Row
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from . import inbox, protection
from .community_visibility import PUBLIC_COMMENTS, community_db
from . import community_files as files, sso
from .user_rating import account_badges, tiered, with_tier
from .operator_badges import badge
from .auth import ProblemsUser, optional_problems_user, require_problems_user
from .db import now
from .config import settings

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
CREATE TABLE IF NOT EXISTS community_post_marks (
    post_id TEXT NOT NULL REFERENCES community_posts(post_id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('like','bookmark')),
    PRIMARY KEY(post_id, kind, account_id)
);
CREATE INDEX IF NOT EXISTS community_marks_account ON community_post_marks(account_id, kind, post_id);
CREATE TABLE IF NOT EXISTS community_seen_posts (
    post_id TEXT NOT NULL REFERENCES community_posts(post_id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    PRIMARY KEY(post_id, account_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS community_comment_likes (
    comment_id TEXT NOT NULL REFERENCES community_comments(comment_id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    PRIMARY KEY(comment_id, account_id)
);
"""

GUIDE_VERSION = 1


def init_board(db):
    (settings.data_dir / "community.sqlite3").touch(mode=0o600, exist_ok=True)
    community_db(db)
    with db:
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS board.pins (
                post_id TEXT PRIMARY KEY, priority INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS board.pin_order ON pins(priority);
            CREATE TABLE IF NOT EXISTS board.hidden_posts (
                post_id TEXT PRIMARY KEY, operator_id TEXT NOT NULL, hidden_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS board.hidden_comments (
                comment_id TEXT PRIMARY KEY, operator_id TEXT NOT NULL, hidden_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS board.posting_restrictions (
                account_id TEXT PRIMARY KEY, restriction_id TEXT UNIQUE NOT NULL, handle TEXT NOT NULL,
                operator_id TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS board.comment_restrictions (
                restriction_id TEXT PRIMARY KEY REFERENCES posting_restrictions(restriction_id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS board.reports (
                report_id TEXT PRIMARY KEY NOT NULL,
                post_id TEXT NOT NULL, comment_id TEXT NOT NULL, kind TEXT NOT NULL,
                reporter_id TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
                author_id TEXT NOT NULL, author_handle TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', reviewer_id TEXT, reviewed_at TEXT,
                note TEXT NOT NULL DEFAULT '', did_hide INTEGER NOT NULL DEFAULT 0,
                did_restrict INTEGER NOT NULL DEFAULT 0,
                UNIQUE(post_id, comment_id, reporter_id)
            );
            CREATE INDEX IF NOT EXISTS board.report_queue ON reports(status, created_at DESC, report_id DESC);
            CREATE TABLE IF NOT EXISTS board.agreements (
                account_id TEXT PRIMARY KEY, version INTEGER NOT NULL, accepted_at TEXT NOT NULL
            );
        """)
        db.execute("DELETE FROM board.pins WHERE post_id NOT IN (SELECT post_id FROM community_posts)")
        db.execute("DELETE FROM board.hidden_posts WHERE post_id NOT IN (SELECT post_id FROM community_posts)")
        db.execute("DELETE FROM board.hidden_comments WHERE comment_id NOT IN (SELECT comment_id FROM community_comments)")
    db.execute("DETACH DATABASE board")


Db = Annotated[Connection, Depends(community_db)]
Viewer = Annotated[ProblemsUser | None, Depends(optional_problems_user)]


class GuideAgreement(BaseModel):
    version: int
    accepted: Literal[True]


Member = Annotated[ProblemsUser, Depends(require_problems_user)]


def _operator(account):
    return bool(account and account.handle and account.can_manage_community)


def _require_operator(account: Member):
    if not _operator(account):
        raise HTTPException(403, "문제집 커뮤니티 관리 권한이 필요합니다.")
    return account


Operator = Annotated[ProblemsUser, Depends(_require_operator)]


def _comments_for(account):
    return "community_comments" if _operator(account) else PUBLIC_COMMENTS


def _restricted(db, account):
    return db.execute("""SELECT c.restriction_id IS NOT NULL AS comments
                         FROM board.posting_restrictions p LEFT JOIN board.comment_restrictions c USING(restriction_id)
                         WHERE p.account_id=?""", (account.account_id,)).fetchone()


def _require_posting(db, account, *, comment=False):
    restriction = _restricted(db, account)
    if restriction and restriction["comments"]:
        raise HTTPException(403, detail={"code": "community_posting_restricted",
                                         "message": "운영자가 게시글과 댓글, 답글 작성을 제한했습니다."})
    if restriction and not comment:
        raise HTTPException(403, detail={"code": "community_posting_restricted",
                                         "message": "운영자가 게시글 작성을 제한했습니다."})


@router.get("/guide")
def guide(db: Db, account: Member):
    accepted = db.execute("SELECT 1 FROM board.agreements WHERE account_id=? AND version=?",
                          (account.account_id, GUIDE_VERSION)).fetchone() is not None
    status = {"version": GUIDE_VERSION, "accepted": accepted}
    if restriction := _restricted(db, account):
        status["posting_restricted"] = True
        if restriction["comments"]:
            status["comments_restricted"] = True
    return status


@router.put("/guide")
def accept_guide(payload: GuideAgreement, db: Db, account: Member):
    if payload.version != GUIDE_VERSION:
        raise HTTPException(409, "가이드가 변경되었습니다. 새로고침 후 다시 확인해 주세요.")
    db.execute("""INSERT INTO board.agreements VALUES (?, ?, ?)
               ON CONFLICT(account_id) DO UPDATE SET version=excluded.version, accepted_at=excluded.accepted_at
               WHERE version!=excluded.version""", (account.account_id, GUIDE_VERSION, now()))
    return guide(db, account)


def require_writer(db: Db, account: Member):
    if not guide(db, account)["accepted"]:
        raise HTTPException(403, {"code": "problems_community_guide_required", "message": "커뮤니티 가이드에 동의해 주세요."})
    return account


Writer = Annotated[ProblemsUser, Depends(require_writer)]
Category = Literal["general", "question"]
QuestionType = Literal["question", "statement_error", "judge_error", "translation_error", "other"]
QUESTION_TYPE_COLUMN = ("question_type TEXT CHECK(question_type IS NULL OR question_type IN "
                        "('question','statement_error','judge_error','translation_error','other'))")
ProblemId = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]*$", max_length=18)]


class PostText(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10000)]


class NewPost(PostText):
    pinned: bool = False
    category: Category
    problem_id: ProblemId | None = None
    question_type: QuestionType | None = None

    @model_validator(mode="after")
    def validate_question_type(self):
        if self.category != "question" and self.question_type is not None:
            raise ValueError("질문 글에서만 질문 유형을 선택할 수 있습니다.")
        return self


class CommentText(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


EntryId = Annotated[str, StringConstraints(pattern="^[0-9a-f]{32}$")]


class SeenPosts(BaseModel):
    post_ids: list[EntryId] = Field(min_length=1, max_length=50)


def _has_unseen(db, viewer) -> bool:
    return db.execute("""
        SELECT 1 FROM community_posts AS p WHERE
        (? OR p.post_id NOT IN (SELECT post_id FROM board.hidden_posts)) AND NOT EXISTS (
            SELECT 1 FROM community_seen_posts WHERE post_id=p.post_id AND account_id=?
        ) LIMIT 1
    """, (_operator(viewer), viewer.account_id)).fetchone() is not None


@router.get("/unseen")
def unseen_posts(db: Db, viewer: Viewer, response: Response, after: EntryId | None = None):
    response.headers["Cache-Control"] = "private, no-store"
    if viewer:
        return {"unseen": _has_unseen(db, viewer)}
    # Guests compare public IDs locally, without sending browsing history to the server.
    ids = [r[0] for r in db.execute(
        """SELECT post_id FROM community_posts WHERE post_id>?
           AND post_id NOT IN (SELECT post_id FROM board.hidden_posts) ORDER BY post_id LIMIT 501""", (after or "",))]
    return {"post_ids": ids[:500], "next": ids[499] if len(ids) > 500 else None}


@router.put("/seen")
def mark_seen(payload: SeenPosts, db: Db, viewer: Viewer):
    if not viewer:
        raise HTTPException(401, "로그인이 필요합니다.")
    db.executemany("""
        INSERT OR IGNORE INTO community_seen_posts(post_id, account_id)
        SELECT post_id, ? FROM community_posts WHERE post_id=?
        AND (? OR post_id NOT IN (SELECT post_id FROM board.hidden_posts))
    """, ((viewer.account_id, post_id, _operator(viewer)) for post_id in set(payload.post_ids)))
    return {"unseen": _has_unseen(db, viewer)}


class NewComment(CommentText):
    reply_to_id: EntryId | None = None


class EditComment(CommentText):
    remove_files: list[EntryId] = Field(default_factory=list, max_length=files.MAX_FILES)


class EditPost(PostText):
    remove_files: list[EntryId] = Field(default_factory=list, max_length=files.MAX_FILES)


def init_community(connection: Connection) -> None:
    with connection:
        connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + files.SCHEMA + inbox.SCHEMA)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(community_posts)")}
        if "question_type" not in columns:
            connection.execute("ALTER TABLE community_posts ADD COLUMN " + QUESTION_TYPE_COLUMN)
        if "question_status" not in columns:
            connection.execute("""ALTER TABLE community_posts ADD COLUMN question_status TEXT
                CHECK(question_status IS NULL OR
                      (category = 'question' AND question_status IN ('in_progress', 'resolved')))""")
        if "question_credit" not in columns:
            connection.execute("""ALTER TABLE community_posts ADD COLUMN question_credit TEXT
                CHECK(question_credit IS NULL OR (category='question' AND problem_id IS NOT NULL AND
                      question_credit IN ('data', 'statement', 'translation', 'judge', 'improvement')))""")
        if "edited_at" not in columns:
            connection.execute("ALTER TABLE community_posts ADD COLUMN edited_at TEXT")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(community_comments)")}
        for name, definition in (
            ("edited_at", "TEXT"),
            ("root_id", "TEXT REFERENCES community_comments(comment_id) ON DELETE CASCADE"),
            ("reply_to_id", "TEXT REFERENCES community_comments(comment_id) ON DELETE SET NULL"),
            ("deleted", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                connection.execute(f"ALTER TABLE community_comments ADD COLUMN {name} {definition}")
        connection.execute("CREATE INDEX IF NOT EXISTS community_roots ON community_comments(post_id,root_id,created_at,comment_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS community_replies ON community_comments(root_id,created_at,comment_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS community_targets ON community_comments(reply_to_id)")
    with connection:
        connection.execute("DELETE FROM inbox_events WHERE milestone IS NULL AND created_at<?",
                           (int(time.time()) - inbox.RETENTION,))
    init_board(connection)
    files.cleanup(connection)


def _can_delete(row: Row, account: ProblemsUser | None) -> bool:
    return bool(account and account.handle and (
        _operator(account) or row["author_account_id"] == account.account_id
    ))


def _post(row, account, attachments=()):
    return {
        "post_id": row["post_id"],
        **({"can_moderate": True, "hidden": bool(row["hidden"])} if _operator(account) else {}),
        "pinned": row["priority"] is not None,
        "can_move_up": bool(row["can_move_up"]),
        "can_move_down": bool(row["can_move_down"]),
        "author_handle": row["author_handle"],
        **badge(row["author_account_id"], row["author_handle"]),
        "title": row["title"],
        "body": row["body"],
        "has_reported": bool(row["has_reported"]),
        "category": row["category"],
        "question_status": row["question_status"],
        **({"question_credit": row["question_credit"]} if _operator(account) else {}),
        "question_type": (row["question_type"] or "question") if row["category"] == "question" else None,
        "problem_id": str(row["problem_id"]) if row["problem_id"] is not None else None,
        "problem_title": row["problem_title"],
        "created_at": row["created_at"],
        "comment_count": row["comment_count"],
        "bookmarked": bool(row["bookmarked"]),
        "attachment_count": row["attachment_count"],
        "can_delete": _can_delete(row, account),
        "can_edit": bool(account and account.handle and row["author_account_id"] == account.account_id),
        "edited_at": row["edited_at"],
        "like_count": row["like_count"],
        "liked": bool(row["liked"]),
        "attachments": list(attachments),
    }


def _comment(row, account, attachments=()):
    return {
        "comment_id": row["comment_id"],
        "deleted": bool(row["deleted"]),
        **({"can_moderate": True, "hidden": bool(row["hidden"])}
           if _operator(account) and not row["deleted"] else {}),
        "root_id": row["root_id"],
        "reply_count": row["reply_count"],
        "reply_to_handle": row["reply_to_handle"] or None,
        "is_author": bool(row["is_author"]),
        "author_handle": row["author_handle"],
        **badge(row["author_account_id"], row["author_handle"]),
        "body": row["body"],
        "has_reported": bool(row["has_reported"]),
        "created_at": row["created_at"],
        "can_delete": not row["deleted"] and _can_delete(row, account),
        "can_edit": bool(account and account.handle and row["author_account_id"] == account.account_id),
        "edited_at": row["edited_at"],
        "like_count": row["like_count"],
        "liked": bool(row["liked"]),
        "attachments": list(attachments),
    }


def _post_selection(viewer):
    comments = _comments_for(viewer)
    return f"""
SELECT posts.*, linked_problem.title AS problem_title, pin.priority,
    EXISTS(SELECT 1 FROM board.reports WHERE post_id=posts.post_id AND comment_id='' AND reporter_id=?1) AS has_reported,
    EXISTS(SELECT 1 FROM board.hidden_posts WHERE post_id=posts.post_id) AS hidden,
    pin.priority < (SELECT MAX(priority) FROM board.pins) AS can_move_up,
    pin.priority > (SELECT MIN(priority) FROM board.pins) AS can_move_down,
    (SELECT count(*) FROM community_post_marks WHERE post_id=posts.post_id AND kind='like') AS like_count,
    EXISTS(SELECT 1 FROM community_post_marks WHERE post_id=posts.post_id AND kind='like' AND account_id=?1) AS liked,
    EXISTS(SELECT 1 FROM community_post_marks WHERE post_id=posts.post_id AND kind='bookmark' AND account_id=?) AS bookmarked,
    (SELECT count(*) FROM community_files WHERE post_id=posts.post_id AND comment_id IS NULL) AS attachment_count, (
    SELECT count(*) FROM {comments} AS comments WHERE comments.post_id = posts.post_id AND NOT comments.deleted
) AS comment_count FROM community_posts AS posts
LEFT JOIN board.pins AS pin ON pin.post_id=posts.post_id
LEFT JOIN publications AS linked_problem
    ON linked_problem.id = posts.problem_id AND linked_problem.status = 'approved'
"""


def _comment_selection(viewer):
    comments = _comments_for(viewer)
    return f"""
SELECT c.*, p.author_account_id=c.author_account_id AS is_author, target.author_handle AS reply_to_handle,
    EXISTS(SELECT 1 FROM board.reports WHERE post_id=c.post_id AND comment_id=c.comment_id AND reporter_id=?1) AS has_reported,
    EXISTS(SELECT 1 FROM board.hidden_comments WHERE comment_id=c.comment_id) AS hidden,
    (SELECT count(*) FROM {comments} WHERE root_id=c.comment_id) AS reply_count,
    (SELECT count(*) FROM community_comment_likes WHERE comment_id=c.comment_id) AS like_count,
    EXISTS(SELECT 1 FROM community_comment_likes WHERE comment_id=c.comment_id AND account_id=?1) AS liked
FROM {comments} c JOIN community_posts p ON p.post_id=c.post_id
LEFT JOIN {comments} target ON target.comment_id=c.reply_to_id
"""


def _viewer(account):
    return account.account_id if account else None


def _require_post(db: Connection, post_id: str, account) -> Row:
    row = db.execute(_post_selection(account) + " WHERE posts.post_id = ?", (_viewer(account), _viewer(account), post_id)).fetchone()
    if row is None or (row["hidden"] and not _operator(account)):
        raise HTTPException(404, detail="게시글을 찾을 수 없습니다.")
    return row


@router.get("/posts")
def list_posts(
    db: Db,
    viewer: Viewer,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    category: Category | None = None,
    scope: Literal["all", "mine", "commented", "bookmarked", "hidden"] = "all",
    question_type: QuestionType | None = None,
    problem_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    q: Annotated[str, Query(max_length=120)] = "",
):
    db.execute("BEGIN")
    conditions = []
    parameters = []
    if scope == "hidden":
        _require_operator(viewer)
        conditions.append("posts.post_id IN (SELECT post_id FROM board.hidden_posts)")
    elif not _operator(viewer):
        conditions.append("posts.post_id NOT IN (SELECT post_id FROM board.hidden_posts)")
    if scope not in {"all", "hidden"}:
        if viewer is None:
            raise HTTPException(401, detail="로그인이 필요합니다.")
        if scope == "mine":
            conditions.append("posts.author_account_id = ?")
        elif scope == "bookmarked":
            conditions.append("posts.post_id IN (SELECT post_id FROM community_post_marks WHERE account_id=? AND kind='bookmark')")
        else:
            conditions.append(f"posts.post_id IN (SELECT post_id FROM {_comments_for(viewer)} WHERE author_account_id = ?)")
        parameters.append(viewer.account_id)
    if question_type is not None:
        if category == "general":
            raise HTTPException(422, detail="질문 유형은 질문 게시글에서만 사용할 수 있습니다.")
        conditions.append("posts.category = 'question' AND COALESCE(posts.question_type,'question') = ?")
        parameters.append(question_type)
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
        _post_selection(viewer) + where + " ORDER BY pin.priority DESC, posts.created_at DESC, posts.post_id DESC LIMIT ? OFFSET ?",
        (_viewer(viewer), _viewer(viewer), *parameters, limit, offset),
    ).fetchall()
    items = tiered(rows, lambda row: _post(row, viewer))
    _add_avatars(rows, items)
    return {
        "items": items,
        "total": total,
        "next_offset": offset + limit if offset + limit < total else None,
    }


@router.post("/posts", status_code=201)
def create_post(payload: NewPost, db: Db, account: Writer, request: Request):
    protection.check(request, account, "post", payload.body)
    return _create_post(payload, db, account)


@router.post("/posts/with-files", status_code=201)
async def create_post_files(request: Request, db: Db, account: Writer):
    return await files.multipart(request, NewPost, _create_post, admit=lambda data: protection.check(request, account, "post", data.body),
                                 db=db, account=account)


def _create_post(payload, db, account, uploads=()):
    db.execute("BEGIN IMMEDIATE")
    _require_posting(db, account)
    if payload.pinned:
        _require_moderator(account)
    post_id = uuid4().hex
    problem_id = int(payload.problem_id) if payload.problem_id is not None else None
    inserted = db.execute(
        """
        INSERT INTO community_posts(post_id, author_account_id, author_handle, title, body, category, problem_id, created_at, question_type)
        SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?
        WHERE ? IS NULL OR EXISTS (SELECT 1 FROM publications WHERE id = ? AND status = 'approved')
        """,
        (post_id, account.account_id, account.handle, payload.title, payload.body,
         payload.category, problem_id, now(),
         (payload.question_type or "question") if payload.category == "question" else None, problem_id, problem_id),
    )
    if not inserted.rowcount:
        raise HTTPException(404, detail="공개된 문제를 찾을 수 없습니다.")
    if payload.pinned:
        _pin(db, post_id)
    files.attach(db, uploads, account.account_id, post_id)
    return with_tier(_post(_require_post(db, post_id, account), account,
                           files.by_entry(db, post_id).get(None, [])), account.account_id)


class QuestionStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_status: Literal["in_progress", "resolved"] | None
    question_credit: Literal["data", "statement", "translation", "judge", "improvement"] | None = None


@router.put("/posts/{post_id}/question-status")
def change_question_status(post_id: EntryId, payload: QuestionStatusUpdate, db: Db, account: Operator):
    db.execute("BEGIN IMMEDIATE")
    post = _require_post(db, post_id, account)
    if post["category"] != "question":
        raise HTTPException(422, "문제 질문에만 처리 상태를 표시할 수 있습니다.")
    if "question_credit" in payload.model_fields_set:
        if payload.question_credit and post["problem_id"] is None:
            raise HTTPException(422, "문제에 연결된 질문에만 기여자를 표시할 수 있습니다.")
        db.execute("UPDATE community_posts SET question_credit=? WHERE post_id=?",
                   (payload.question_credit, post_id))
    db.execute("UPDATE community_posts SET question_status=? WHERE post_id=?",
               (payload.question_status, post_id))
    return payload.model_dump(exclude_unset=True)


class PinAction(BaseModel):
    action: Literal["pin", "unpin", "up", "down"]


def _require_moderator(account):
    if not account.is_service_master:
        raise HTTPException(403, "관리자만 게시글을 고정할 수 있습니다.")


def _pin(db, post_id):
    db.execute("INSERT OR IGNORE INTO board.pins SELECT ?, COALESCE(MAX(priority),0)+1 FROM board.pins",
               (post_id,))


@router.put("/posts/{post_id}/pin")
def change_pin(post_id: str, payload: PinAction, db: Db, account: Member):
    _require_moderator(account)
    db.execute("BEGIN IMMEDIATE")
    priority = _require_post(db, post_id, account)["priority"]
    if payload.action == "pin":
        _pin(db, post_id)
    elif payload.action == "unpin":
        db.execute("DELETE FROM board.pins WHERE post_id=?", (post_id,))
    elif priority is not None:
        direction = "> ? ORDER BY priority" if payload.action == "up" else "< ? ORDER BY priority DESC"
        other = db.execute("SELECT post_id,priority FROM board.pins WHERE priority " + direction + " LIMIT 1",
                           (priority,)).fetchone()
        if other:
            db.executemany("UPDATE board.pins SET priority=? WHERE post_id=?",
                           [(priority, other["post_id"]), (other["priority"], post_id)])
    return {"pinned": _require_post(db, post_id, account)["priority"] is not None}


REASON_TEMPLATES = {
    "광고·홍보": "커뮤니티 주제와 관련 없는 광고나 홍보가 포함되어 있습니다.",
    "중복·도배": "같은 내용이 반복해서 게시되었습니다.",
    "욕설·비방": "다른 이용자를 모욕하거나 비방하는 표현이 포함되어 있습니다.",
    "개인정보 노출": "공개해서는 안 되는 개인정보가 포함되어 있습니다.",
    "대회 풀이 유출": "진행 중인 대회 문제의 정답이나 풀이가 포함되어 있습니다.",
}


class Moderation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(default="", max_length=300)


class Visibility(Moderation):
    hidden: bool = Field(strict=True)


def _notify_author(db, entry, actor, action, reason):
    if entry["author_account_id"] == actor:
        return
    if not reason:
        raise HTTPException(422, "작성자에게 전달할 사유를 입력해 주세요.")
    inbox.moderation_notice(db, entry, action, reason)


def hide_entry(db, entry, actor, reason):
    if "comment_id" in entry.keys():
        saved = db.execute("INSERT OR IGNORE INTO board.hidden_comments VALUES (?, ?, ?)",
                           (entry["comment_id"], actor, now()))
    else:
        saved = db.execute("INSERT OR IGNORE INTO board.hidden_posts VALUES (?, ?, ?)",
                           (entry["post_id"], actor, now()))
    if saved.rowcount:
        _notify_author(db, entry, actor, "hidden", reason)
    return bool(saved.rowcount)


@router.put("/posts/{post_id}/visibility")
def change_visibility(post_id: EntryId, payload: Visibility, db: Db, account: Operator):
    db.execute("BEGIN IMMEDIATE")
    post = _require_post(db, post_id, account)
    if payload.hidden:
        hide_entry(db, post, account.account_id, payload.reason)
    else:
        db.execute("DELETE FROM board.hidden_posts WHERE post_id=?", (post_id,))
    return {"hidden": payload.hidden}


@router.put("/posts/{post_id}/comments/{comment_id}/visibility")
def change_comment_visibility(post_id: EntryId, comment_id: EntryId, payload: Visibility, db: Db, account: Operator):
    db.execute("BEGIN IMMEDIATE")
    _require_post(db, post_id, account)
    comment = _require_comment(db, post_id, comment_id, account)
    if payload.hidden:
        hide_entry(db, comment, account.account_id, payload.reason)
    else:
        db.execute("DELETE FROM board.hidden_comments WHERE comment_id=?", (comment_id,))
    return {"hidden": payload.hidden}


class Restriction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    comment_id: EntryId | None = None
    handle: str = Field(pattern=r"^[a-z0-9_.]{3,24}$")
    post_id: EntryId | None = None


@router.get("/posting-restrictions")
def restrictions(db: Db, account: Operator, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    rows = db.execute("""SELECT p.restriction_id, handle, created_at, c.restriction_id IS NOT NULL AS comments
                         FROM board.posting_restrictions p LEFT JOIN board.comment_restrictions c USING(restriction_id)
                         ORDER BY created_at DESC""")
    return {"items": [{**dict(row), "comments": bool(row["comments"])} for row in rows]}


@router.post("/posting-restrictions")
def restrict_posting(payload: Restriction, db: Db, account: Operator):
    if payload.comment_id and not payload.post_id:
        raise HTTPException(422, "댓글이 속한 게시글을 지정해 주세요.")
    if payload.post_id:
        db.execute("BEGIN IMMEDIATE")
        entry = _require_post(db, payload.post_id, account)
        if payload.comment_id:
            entry = _require_comment(db, payload.post_id, payload.comment_id, account)
        if entry["author_handle"] != payload.handle:
            raise HTTPException(409, "작성자를 다시 확인해 주세요.")
        owner = entry["author_account_id"]
    else:
        profile = sso.call("public-profiles/by-handle", {"handle": payload.handle})
        owner = profile.get("account_id")
        if not owner or profile.get("handle") != payload.handle:
            raise HTTPException(404, "사용자를 찾을 수 없습니다.")
    apply_restriction(db, owner, payload.handle, account.account_id, comments=bool(payload.comment_id))
    return {"restricted": True}


def apply_restriction(db, owner, handle, actor_id, *, comments):
    if owner == actor_id:
        raise HTTPException(409, "본인의 글쓰기는 제한할 수 없습니다.")
    db.execute("""INSERT INTO board.posting_restrictions VALUES (?, ?, ?, ?, ?)
                  ON CONFLICT(account_id) DO NOTHING""",
               (owner, uuid4().hex, handle, actor_id, now()))
    if comments:
        # Extend an existing post-only restriction without losing its release ID.
        db.execute("""INSERT OR IGNORE INTO board.comment_restrictions(restriction_id)
                      SELECT restriction_id FROM board.posting_restrictions WHERE account_id=?""", (owner,))


@router.delete("/posting-restrictions/{restriction_id}")
def allow_posting(restriction_id: EntryId, db: Db, account: Operator):
    db.execute("DELETE FROM board.posting_restrictions WHERE restriction_id=?", (restriction_id,))
    return {"restricted": False}


@router.get("/files/{file_id}")
def download_file(file_id: EntryId, request: Request, db: Db, viewer: Viewer):
    db.execute("BEGIN")
    if not _operator(viewer) and db.execute(f"""
            SELECT 1 FROM community_files f LEFT JOIN {PUBLIC_COMMENTS} c ON f.comment_id=c.comment_id
            WHERE f.file_id=? AND (f.post_id IN (SELECT post_id FROM board.hidden_posts)
                                   OR (f.comment_id IS NOT NULL AND c.comment_id IS NULL))
            """, (file_id,)).fetchone():
        raise HTTPException(404, "첨부파일을 찾을 수 없습니다.")
    return files.download(db, file_id, request)


def _add_avatars(rows, items):
    profiles = sso.public_profiles(row["author_account_id"] for row in rows)
    for row, item in zip(rows, items, strict=True):
        profile = profiles.get(row["author_account_id"])
        # Never pair a historical handle or deleted comment with a different identity.
        if not isinstance(profile, dict) or not item["author_handle"] or profile.get("handle") != item["author_handle"]:
            continue
        for field in ("avatar_url", "avatar_emoji"):
            if isinstance(profile.get(field), str):
                item[field] = profile[field]


@router.get("/posts/{post_id}")
def get_post(
    post_id: str,
    db: Db,
    viewer: Viewer,
    comment_limit: Annotated[int, Query(ge=1, le=100)] = 100,
    comment_offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    sort: Literal["oldest", "latest", "popular"] = "oldest",
):
    db.execute("BEGIN")
    post = _require_post(db, post_id, viewer)
    order = {"oldest": "c.created_at", "latest": "c.created_at DESC",
             "popular": "c.deleted, like_count DESC, c.created_at DESC"}[sort]
    comments = db.execute(
        _comment_selection(viewer) + " WHERE c.post_id=? AND c.root_id IS NULL ORDER BY " + order +
        ", c.comment_id LIMIT ? OFFSET ?", (_viewer(viewer), post_id, comment_limit, comment_offset),
    ).fetchall()
    total = db.execute(f"SELECT count(*) FROM {_comments_for(viewer)} WHERE post_id=? AND root_id IS NULL",
                       (post_id,)).fetchone()[0]
    attachments = files.by_entry(db, post_id, comments)
    tiers = account_badges(row["author_account_id"] for row in [post, *comments])
    next_offset = comment_offset + comment_limit
    article = with_tier(_post(post, viewer, attachments.get(None, [])), post["author_account_id"], tiers)
    items = [with_tier(_comment(row, viewer, attachments.get(row["comment_id"], [])),
                       row["author_account_id"], tiers) for row in comments]
    _add_avatars([post, *comments], [article, *items])
    return {
        "post": article,
        **({"reason_templates": REASON_TEMPLATES} if _operator(viewer) else {}),
        "comments": items,
        "comments_total": total,
        "comments_next_offset": next_offset if next_offset < total else None,
    }


def _require_comment(db, post_id, comment_id, account, *, include_deleted=False):
    row = db.execute(f"SELECT * FROM {_comments_for(account)} WHERE post_id=? AND comment_id=?",
                     (post_id, comment_id)).fetchone()
    if not row or (row["deleted"] and not include_deleted):
        raise HTTPException(404, "댓글을 찾을 수 없습니다.")
    return row


@router.get("/posts/{post_id}/comments/{comment_id}/replies")
def replies(post_id: str, comment_id: str, db: Db, viewer: Viewer,
            offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
            limit: Annotated[int, Query(ge=1, le=50)] = 20):
    db.execute("BEGIN")
    _require_post(db, post_id, viewer)
    root = _require_comment(db, post_id, comment_id, viewer, include_deleted=True)
    if root["root_id"]:
        raise HTTPException(404, "원 댓글을 찾을 수 없습니다.")
    rows = db.execute(_comment_selection(viewer) + """ WHERE c.post_id=? AND c.root_id=?
                      ORDER BY c.created_at, c.comment_id LIMIT ? OFFSET ?""",
                      (_viewer(viewer), post_id, comment_id, limit, offset)).fetchall()
    total = db.execute(f"SELECT count(*) FROM {_comments_for(viewer)} WHERE root_id=?", (comment_id,)).fetchone()[0]
    attachments = files.by_entry(db, post_id, rows, False)
    items = tiered(rows, lambda r: _comment(r, viewer, attachments.get(r["comment_id"], [])))
    _add_avatars(rows, items)
    return {"items": items, "total": total}


@router.post("/posts/{post_id}/comments", status_code=201)
def create_comment(post_id: str, payload: NewComment, db: Db, account: Writer, request: Request):
    protection.check(request, account, "comment", payload.body)
    return _create_comment(post_id, payload, db, account)


@router.post("/posts/{post_id}/comments/with-files", status_code=201)
async def create_comment_files(post_id: str, request: Request, db: Db, account: Writer):
    return await files.multipart(request, NewComment, _create_comment, post_id=post_id, admit=lambda data: protection.check(request, account, "comment", data.body),
                                 db=db, account=account)


def _create_comment(post_id, payload, db, account, uploads=()):
    db.execute("BEGIN IMMEDIATE")
    post = _require_post(db, post_id, account)
    _require_posting(db, account, comment=True)
    target = None
    comment_id = uuid4().hex
    root = None
    if payload.reply_to_id:
        target = _require_comment(db, post_id, payload.reply_to_id, account)
        root = target["root_id"] or target["comment_id"]
    db.execute("""INSERT INTO community_comments(comment_id, post_id, author_account_id, author_handle,
                  body, created_at, root_id, reply_to_id) VALUES(?,?,?,?,?,?,?,?)""",
               (comment_id, post_id, account.account_id, account.handle, payload.body, now(), root, payload.reply_to_id))
    files.attach(db, uploads, account.account_id, post_id, comment_id)
    inbox.comment_created(db, post, comment_id, account.account_id, target)
    row = db.execute(_comment_selection(account) + " WHERE c.comment_id=?", (account.account_id, comment_id)).fetchone()
    attachments = files.by_entry(db, post_id, [row], False)
    return with_tier(_comment(row, account, attachments.get(comment_id, [])), account.account_id)


@router.put("/posts/{post_id}/marks/{kind}")
@router.delete("/posts/{post_id}/marks/{kind}")
def post_mark(post_id: str, kind: Literal["like", "bookmark"], request: Request, db: Db, account: Member):
    db.execute("BEGIN IMMEDIATE")
    post = _require_post(db, post_id, account)
    sql = ("INSERT OR IGNORE INTO community_post_marks(post_id,account_id,kind) VALUES(?,?,?)"
           if request.method == "PUT" else
           "DELETE FROM community_post_marks WHERE post_id=? AND account_id=? AND kind=?")
    changed = db.execute(sql, (post_id, account.account_id, kind)).rowcount
    if changed and kind == "like" and request.method == "PUT":
        inbox.like_added(db, post, account.account_id)
    return {"active": request.method == "PUT"}


@router.put("/posts/{post_id}/comments/{comment_id}/like")
@router.delete("/posts/{post_id}/comments/{comment_id}/like")
def comment_like(post_id: str, comment_id: str, request: Request, db: Db, account: Member):
    db.execute("BEGIN IMMEDIATE")
    _require_post(db, post_id, account)
    comment = _require_comment(db, post_id, comment_id, account)
    sql = ("INSERT OR IGNORE INTO community_comment_likes(comment_id,account_id) VALUES(?,?)"
           if request.method == "PUT" else
           "DELETE FROM community_comment_likes WHERE comment_id=? AND account_id=?")
    changed = db.execute(sql, (comment_id, account.account_id)).rowcount
    if changed and request.method == "PUT":
        inbox.like_added(db, comment, account.account_id)
    return {"active": request.method == "PUT"}


@router.put("/posts/{post_id}")
def edit_post(post_id: str, payload: EditPost, db: Db, account: Writer):
    return _edit(post_id, payload, db, account)


@router.put("/posts/{post_id}/with-files")
async def edit_post_files(post_id: str, request: Request, db: Db, account: Writer):
    return await files.multipart(request, EditPost, _edit, post_id=post_id, db=db, account=account)


@router.put("/posts/{post_id}/comments/{comment_id}")
def edit_comment(post_id: str, comment_id: str, payload: EditComment, db: Db, account: Writer):
    return _edit(post_id, payload, db, account, comment_id)


@router.put("/posts/{post_id}/comments/{comment_id}/with-files")
async def edit_comment_files(post_id: str, comment_id: str, request: Request, db: Db, account: Writer):
    return await files.multipart(request, EditComment, _edit, post_id=post_id, db=db, account=account,
                                 comment_id=comment_id)


def _edit(post_id, payload, db, account, comment_id=None, uploads=()):
    db.execute("BEGIN IMMEDIATE")
    post = _require_post(db, post_id, account)
    _require_posting(db, account, comment=comment_id is not None)
    entry = _require_comment(db, post_id, comment_id, account) if comment_id else post
    if entry["author_account_id"] != account.account_id:
        raise HTTPException(403, "작성자만 수정할 수 있습니다.")
    stored = dict(db.execute("SELECT file_id,size FROM community_files WHERE post_id=? AND comment_id IS ?",
                             (post_id, comment_id)))
    remove = set(payload.remove_files)
    if not remove.issubset(stored):
        raise HTTPException(409, "첨부파일 목록이 바뀌었습니다. 새로고침 후 다시 시도해 주세요.")
    keep = stored.keys() - remove
    if (len(keep) + len(uploads) > files.MAX_FILES or
            sum(stored[key] for key in keep) + sum(f.size for f in uploads) > files.MAX_BYTES):
        raise HTTPException(413, "첨부파일은 최대 5개, 합계 200MB까지 등록할 수 있습니다.")
    if not (remove or uploads or entry["body"] != payload.body or
            (not comment_id and entry["title"] != payload.title)):
        return {"edited_at": entry["edited_at"]}
    edited_at = now()
    if comment_id:
        db.execute("UPDATE community_comments SET body=?,edited_at=? WHERE comment_id=?",
                   (payload.body, edited_at, comment_id))
    else:
        db.execute("UPDATE community_posts SET title=?,body=?,edited_at=? WHERE post_id=?",
                   (payload.title, payload.body, edited_at, post_id))
    db.executemany("DELETE FROM community_files WHERE file_id=?", [(i,) for i in remove])
    files.attach(db, uploads, account.account_id, post_id, comment_id)
    db.commit()
    files.discard(remove)
    return {"edited_at": edited_at}


@router.delete("/posts/{post_id}")
def delete_post(post_id: str, db: Db, account: Member, payload: Moderation | None = None):
    db.execute("BEGIN IMMEDIATE")
    post = _require_post(db, post_id, account)
    if not _can_delete(post, account):
        raise HTTPException(403, "게시글을 삭제할 권한이 없습니다.")
    _notify_author(db, post, account.account_id, "deleted", payload.reason if payload else "")
    ids = [r[0] for r in db.execute("SELECT file_id FROM community_files WHERE post_id=?", (post_id,))]
    db.execute("""DELETE FROM board.hidden_comments WHERE comment_id IN (
                  SELECT comment_id FROM community_comments WHERE post_id=?)""", (post_id,))
    db.execute("DELETE FROM board.pins WHERE post_id=?", (post_id,))
    db.execute("DELETE FROM board.hidden_posts WHERE post_id=?", (post_id,))
    db.execute("DELETE FROM community_posts WHERE post_id=?", (post_id,))
    db.commit()
    files.discard(ids)
    return {"deleted": True}


@router.delete("/posts/{post_id}/comments/{comment_id}")
def delete_comment(post_id: str, comment_id: str, db: Db, account: Member, payload: Moderation | None = None):
    db.execute("BEGIN IMMEDIATE")
    _require_post(db, post_id, account)
    row = _require_comment(db, post_id, comment_id, account)
    if not _can_delete(row, account):
        raise HTTPException(403, "댓글을 삭제할 권한이 없습니다.")
    _notify_author(db, row, account.account_id, "deleted", payload.reason if payload else "")
    ids = [r[0] for r in db.execute("SELECT file_id FROM community_files WHERE comment_id=?", (comment_id,))]
    # Deleting a hidden root must not publish the remaining conversation.
    db.execute("""INSERT OR IGNORE INTO board.hidden_comments(comment_id,operator_id,hidden_at)
                  SELECT c.comment_id,h.operator_id,h.hidden_at FROM community_comments c
                  JOIN board.hidden_comments h ON h.comment_id=c.root_id WHERE c.root_id=?""", (comment_id,))
    db.execute("DELETE FROM board.hidden_comments WHERE comment_id=?", (comment_id,))
    if db.execute("SELECT 1 FROM community_comments WHERE root_id=?", (comment_id,)).fetchone():
        # Retain the conversation anchor without retaining the deleted author's data.
        db.execute("DELETE FROM community_files WHERE comment_id=?", (comment_id,))
        db.execute("DELETE FROM community_comment_likes WHERE comment_id=?", (comment_id,))
        db.execute("""UPDATE community_comments SET deleted=1,body='',author_handle='',author_account_id='',
                      edited_at=NULL WHERE comment_id=?""", (comment_id,))
    else:
        db.execute("DELETE FROM community_comments WHERE comment_id=?", (comment_id,))
        if row["root_id"]:
            db.execute("""DELETE FROM community_comments WHERE comment_id=? AND deleted=1
                          AND NOT EXISTS(SELECT 1 FROM community_comments WHERE root_id=?)""",
                       (row["root_id"], row["root_id"]))
    db.commit()
    files.discard(ids)
    return {"deleted": True}


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid")
    comment_id: EntryId | None = None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


@router.post("/posts/{post_id}/reports")
def report_entry(post_id: EntryId, payload: Report, db: Db, account: Member, request: Request):
    protection.check(request, account, "report")
    db.execute("BEGIN IMMEDIATE")
    post = _require_post(db, post_id, account)
    entry, kind = post, "post"
    if payload.comment_id:
        entry = _require_comment(db, post_id, payload.comment_id, account)
        kind = "reply" if entry["root_id"] else "comment"
    if entry["author_account_id"] == account.account_id:
        raise HTTPException(409, "본인이 작성한 글은 신고할 수 없습니다.")
    # Save the text as seen when reported. Never copy file contents or trust
    # client-supplied ownership, and keep the first submission on retries.
    db.execute('''INSERT INTO board.reports(report_id,post_id,comment_id,kind,reporter_id,reason,
                  created_at,author_id,author_handle,title,body) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(post_id,comment_id,reporter_id) DO NOTHING''',
               (uuid4().hex, post_id, payload.comment_id or "", kind, account.account_id,
                payload.reason, now(), entry["author_account_id"], entry["author_handle"], post["title"], entry["body"]))
    return {"reported": True}


@router.get("/posts/{post_id}/comments/{comment_id}/position")
def comment_position(post_id: EntryId, comment_id: EntryId, db: Db, account: Operator):
    # Match the latest-first thread order and oldest-first reply order at the
    # time the operator opens a report, including ties and deleted anchors.
    db.execute("BEGIN")
    _require_post(db, post_id, account)
    entry = _require_comment(db, post_id, comment_id, account)
    root = entry
    reply_index = 0
    if entry["root_id"]:
        root = _require_comment(db, post_id, entry["root_id"], account, include_deleted=True)
        reply_index = db.execute('''SELECT count(*) FROM community_comments WHERE root_id=?
                                 AND (created_at, comment_id) < (?, ?)''',
                                 (entry["root_id"], entry["created_at"], comment_id)).fetchone()[0]
    index = db.execute('''SELECT count(*) FROM community_comments WHERE post_id=? AND root_id IS NULL
                          AND (created_at>? OR (created_at=? AND comment_id<?))''',
                       (post_id, root["created_at"], root["created_at"], root["comment_id"])).fetchone()[0]
    return {"root_id": root["comment_id"], "comment_index": index, "reply_index": reply_index}
