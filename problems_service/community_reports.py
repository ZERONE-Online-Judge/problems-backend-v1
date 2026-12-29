"""Review community reports through the authenticated Core admin bridge."""

from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

from . import sso
from .community import Db, EntryId, REASON_TEMPLATES, apply_restriction, hide_entry
from .db import now

router = APIRouter(prefix="/community-reports")
Decision = Literal["sanctioned", "dismissed"]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Decision
    hide: bool = False
    restrict: bool = False
    notice_reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] = ""
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""


@router.get("")
def reports(db: Db, response: Response, status: Literal["pending", "sanctioned", "dismissed"] = "pending",
            offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
            limit: Annotated[int, Query(ge=1, le=50)] = 20):
    response.headers["Cache-Control"] = "private, no-store"
    db.execute("BEGIN")
    counts = dict(db.execute("SELECT status,count(*) FROM board.reports GROUP BY status"))
    rows = db.execute("""
        SELECT r.report_id, r.post_id, r.comment_id, r.kind, r.author_handle, r.title, r.body,
               r.reason, r.created_at, r.status, r.reviewed_at, r.reviewer_id, r.note, r.did_hide, r.did_restrict,
               p.post_id IS NULL OR (r.comment_id!='' AND (c.comment_id IS NULL OR c.deleted)) AS deleted,
               EXISTS(SELECT 1 FROM board.hidden_posts WHERE post_id=r.post_id) OR
               EXISTS(SELECT 1 FROM board.hidden_comments WHERE comment_id IN (r.comment_id,c.root_id)) AS hidden
        FROM board.reports r
        LEFT JOIN community_posts p ON p.post_id=r.post_id
        LEFT JOIN community_comments c ON c.comment_id=r.comment_id
        WHERE r.status=? ORDER BY r.created_at DESC,r.report_id DESC LIMIT ? OFFSET ?
    """, (status, limit, offset)).fetchall()
    db.commit()
    reviewers = sso.public_profiles(row["reviewer_id"] for row in rows if row["reviewer_id"])
    items = []
    for row in rows:
        item = dict(row)
        reviewer = item.pop("reviewer_id")
        item["reviewer_handle"] = (reviewers.get(reviewer) or {}).get("handle")
        for field in ("deleted", "hidden", "did_hide", "did_restrict"):
            item[field] = bool(item[field])
        items.append(item)
    return {"data": {"items": items, "total": counts.get(status, 0), "counts": counts,
                     "reason_templates": REASON_TEMPLATES}}


@router.post("/{report_id}")
def review(report_id: EntryId, payload: Review, db: Db,
           actor: Annotated[str, Header(alias="X-Core-Admin-Actor", pattern=r"^[A-Za-z0-9_-]{1,64}$")]):
    if payload.status == "dismissed" and (payload.hide or payload.restrict):
        raise HTTPException(422, "이상 없음으로 처리할 때는 제재를 선택할 수 없습니다.")
    db.execute("BEGIN IMMEDIATE")
    report = db.execute("SELECT * FROM board.reports WHERE report_id=?", (report_id,)).fetchone()
    if not report:
        raise HTTPException(404, "신고를 찾을 수 없습니다.")
    if report["status"] != "pending":
        raise HTTPException(409, "이미 처리된 신고입니다. 목록을 새로고침해 주세요.")
    timestamp = now()
    if payload.hide:
        if report["comment_id"]:
            entry = db.execute("""SELECT * FROM community_comments WHERE post_id=? AND comment_id=? AND NOT deleted""",
                               (report["post_id"], report["comment_id"])).fetchone()
        else:
            entry = db.execute("SELECT * FROM community_posts WHERE post_id=?", (report["post_id"],)).fetchone()
        # The report and the internal review note must never be sent to the author.
        if not entry or not hide_entry(db, entry, actor, payload.notice_reason):
            raise HTTPException(409, "이미 삭제되었거나 비공개인 글입니다. 목록을 새로고침해 주세요.")
    if payload.restrict:
        apply_restriction(db, report["author_id"], report["author_handle"], actor, comments=True)
    db.execute("""UPDATE board.reports SET status=?, reviewer_id=?, reviewed_at=?, note=?, did_hide=?, did_restrict=?
                  WHERE report_id=?""",
               (payload.status, actor, timestamp, payload.note, payload.hide, payload.restrict, report_id))
    return {"data": {"status": payload.status}}
