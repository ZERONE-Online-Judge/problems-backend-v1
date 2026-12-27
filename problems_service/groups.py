"""Account-scoped study groups, membership and invitations."""

from datetime import datetime, timezone
from html import escape
from sqlite3 import Connection, Row
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, EmailStr, StringConstraints, TypeAdapter, ValidationError,
    field_validator, model_validator,
)

from .user_rating import account_badges, tiered, with_tier
from .operator_badges import badge, marked_row
from . import sso, statistics
from .auth import ProblemsUser, optional_problems_user, require_problems_user
from .db import get_db, now

SCHEMA = """
CREATE TABLE IF NOT EXISTS study_groups (
    id TEXT PRIMARY KEY,
    owner_handle TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    visibility TEXT NOT NULL CHECK (visibility IN ('public', 'private')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS study_groups_listing ON study_groups(visibility, created_at DESC, id);
CREATE TABLE IF NOT EXISTS study_group_members (
    group_id TEXT NOT NULL REFERENCES study_groups(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    handle TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('owner', 'admin', 'member')),
    joined_at TEXT NOT NULL,
    PRIMARY KEY(group_id, account_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS study_groups_owner ON study_group_members(group_id) WHERE role = 'owner';
CREATE INDEX IF NOT EXISTS study_group_members_account ON study_group_members(account_id, group_id);
CREATE TABLE IF NOT EXISTS study_group_invitations (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES study_groups(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    target_handle TEXT NOT NULL,
    inviter_handle TEXT NOT NULL,
    inviter_account_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'declined')),
    created_at TEXT NOT NULL,
    UNIQUE(group_id, account_id)
);
CREATE INDEX IF NOT EXISTS study_group_invitations_inbox
    ON study_group_invitations(account_id, status, created_at DESC);
CREATE TABLE IF NOT EXISTS study_group_posts (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES study_groups(id) ON DELETE CASCADE,
    author_account_id TEXT NOT NULL,
    author_handle TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    edited_at TEXT
);
CREATE INDEX IF NOT EXISTS study_group_posts_recent
    ON study_group_posts(group_id, created_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS study_group_comments (
    id TEXT PRIMARY KEY,
    post_id TEXT NOT NULL REFERENCES study_group_posts(id) ON DELETE CASCADE,
    author_account_id TEXT NOT NULL,
    author_handle TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS study_group_comments_thread ON study_group_comments(post_id, created_at, id);
CREATE TABLE IF NOT EXISTS study_group_practices (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES study_groups(id) ON DELETE CASCADE,
    workbook_id TEXT NOT NULL REFERENCES workbooks(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL CHECK (starts_at < ends_at),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS study_group_practices_schedule ON study_group_practices(group_id, starts_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS study_group_practices_workbook ON study_group_practices(workbook_id);
"""

router = APIRouter(prefix="/groups", tags=["groups"])
Db = Annotated[Connection, Depends(get_db)]
Viewer = Annotated[ProblemsUser | None, Depends(optional_problems_user)]
Member = Annotated[ProblemsUser, Depends(require_problems_user)]
GroupId = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
PageLimit = Annotated[int, Query(ge=1, le=50)]
Offset = Annotated[int, Query(ge=0, le=2**31 - 1)]
MANAGERS = {"owner", "admin"}
ROLES = MANAGERS | {"member"}
EMAIL = TypeAdapter(EmailStr)


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GroupInput(Payload):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    visibility: Literal["public", "private"]


class GroupInvite(Payload):
    identifier: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=254)]


class InviteDecision(Payload):
    decision: Literal["accept", "decline"]


class MemberRole(Payload):
    role: Literal["admin", "member"]


class BoardPost(Payload):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10000)]


class BoardComment(Payload):
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]


class PracticeInput(Payload):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    workbook_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
    starts_at: AwareDatetime
    ends_at: AwareDatetime

    @field_validator("starts_at", "ends_at", mode="before")
    @classmethod
    def to_utc(cls, value):
        if not isinstance(value, str):
            raise ValueError("시간대가 포함된 날짜와 시간을 입력해 주세요.")
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is not None:
                return parsed.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
        raise ValueError("시간대가 포함된 날짜와 시간을 입력해 주세요.")

    @model_validator(mode="after")
    def ordered(self):
        if self.starts_at >= self.ends_at:
            raise ValueError("연습 종료 시간은 시작 시간 이후여야 합니다.")
        return self


def init_groups(db: Connection) -> None:
    db.executescript(SCHEMA)
    if not any(column["name"] == "inviter_account_id" for column in db.execute("PRAGMA table_info(study_group_invitations)")):
        db.execute("ALTER TABLE study_group_invitations ADD COLUMN inviter_account_id TEXT")
    if not any(column["name"] == "edited_at" for column in db.execute("PRAGMA table_info(study_group_posts)")):
        db.execute("ALTER TABLE study_group_posts ADD COLUMN edited_at TEXT")


def account_id(viewer: ProblemsUser | None) -> str | None:
    return viewer.account_id if viewer and viewer.handle else None


def role_for(db: Connection, group_id: str, viewer: ProblemsUser | None) -> str | None:
    row = db.execute(
        "SELECT role FROM study_group_members WHERE group_id = ? AND account_id = ?",
        (group_id, account_id(viewer)),
    ).fetchone()
    return row["role"] if row else None


SELECTION = """
SELECT g.*,
       (SELECT account_id FROM study_group_members WHERE group_id = g.id AND role = 'owner') AS owner_id,
       (SELECT COUNT(*) FROM study_group_members WHERE group_id = g.id) AS member_count,
       (SELECT COUNT(*) FROM workbooks WHERE group_id = g.id) AS workbook_count,
       (SELECT COUNT(*) FROM workbooks WHERE group_id = g.id AND visibility = 'public') AS public_workbook_count,
       (SELECT role FROM study_group_members WHERE group_id = g.id AND account_id = ?) AS role
FROM study_groups AS g
"""


def _group(db: Connection, group_id: str, viewer: ProblemsUser | None, allowed=None) -> Row:
    row = db.execute(SELECTION + " WHERE g.id = ?", (account_id(viewer), group_id)).fetchone()
    if row is None or (row["visibility"] == "private" and row["role"] is None):
        raise HTTPException(404, detail="그룹을 찾을 수 없습니다.")
    if allowed is not None and row["role"] not in allowed:
        raise HTTPException(403, detail="이 그룹에서 이 작업을 할 권한이 없습니다.")
    return row


def _summary(row: Row) -> dict:
    return {
        "id": row["id"], "name": row["name"], "description": row["description"],
        "visibility": row["visibility"], "owner_handle": row["owner_handle"],
        **badge(row["owner_id"], row["owner_handle"]),
        "member_count": row["member_count"], "role": row["role"],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "workbook_count": row["workbook_count"] if row["role"] else row["public_workbook_count"],
    }


def _detail(db: Connection, row: Row, viewer: ProblemsUser | None) -> dict:
    from .workbooks import group_workbooks

    members = db.execute(
        "SELECT account_id, handle, role, joined_at FROM study_group_members WHERE group_id = ? "
        "ORDER BY CASE role WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END, joined_at, handle",
        (row["id"],),
    ).fetchall() if row["role"] else []
    sent = {}
    if row["role"] and viewer:
        # Only the owner sees the complete history. Other members can manage
        # their own outstanding invitations even after a role change.
        outgoing = [dict(item) for item in db.execute(
            "SELECT id, account_id, target_handle, inviter_account_id, inviter_handle, created_at, status FROM study_group_invitations "
            "WHERE group_id = ? AND (? OR (status='pending' AND inviter_account_id=?)) "
            "ORDER BY status = 'pending' DESC, created_at DESC, id",
            (row["id"], row["role"] == "owner", viewer.account_id),
        )]
        if row["role"] == "owner" or outgoing:
            sent["sent_invitations"] = outgoing
    invitations = sent.get("sent_invitations", [])
    owners = {row["owner_id"], *(m["account_id"] for m in members)}
    for invite in invitations:
        owners.update((invite["account_id"], invite["inviter_account_id"]))
    tiers = account_badges(owners)
    profiles = sso.public_profiles(item["account_id"] for item in invitations[:100])
    for invite in invitations:
        profile = profiles.get(invite["account_id"])
        if isinstance(profile, dict) and profile.get("handle") == invite["target_handle"]:
            for field in ("avatar_url", "avatar_emoji"):
                if isinstance(profile.get(field), str):
                    invite[field] = profile[field]
        for role, key in (("target", "account_id"), ("inviter", "inviter_account_id")):
            badge = tiers.get(invite.pop(key), {})
            invite[role + "_tier"] = badge.get("user_tier")
            if "user_tier_source" in badge:
                invite[role + "_tier_source"] = badge["user_tier_source"]
    return {
        **_summary(row), **sent, **tiers.get(row["owner_id"], {}),
        "members": [marked_row(m) | tiers.get(m["account_id"], {}) for m in members],
        "workbooks": group_workbooks(db, row["id"], row["role"], viewer),
    }


@router.get("")
def list_groups(
    db: Db, viewer: Viewer, response: Response,
    scope: Literal["public", "mine"] = "public", q: Annotated[str, Query(max_length=120)] = "",
    limit: PageLimit = 20, offset: Offset = 0,
):
    if scope == "mine":
        if viewer is None:
            raise HTTPException(401, detail="ZOJ에 로그인해 주세요.")
        require_problems_user(viewer)
        where = " WHERE EXISTS (SELECT 1 FROM study_group_members WHERE group_id = g.id AND account_id = ?)"
        arguments = [viewer.account_id]
    else:
        where, arguments = " WHERE g.visibility = 'public'", []
    if query := q.strip():
        term = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where += " AND (g.name LIKE ? ESCAPE '\\' OR g.description LIKE ? ESCAPE '\\')"
        arguments.extend((term, term))
    db.execute("BEGIN")
    count = db.execute("SELECT COUNT(*) FROM study_groups AS g" + where, arguments).fetchone()[0]
    rows = db.execute(
        SELECTION + where + " ORDER BY g.created_at DESC, g.id DESC LIMIT ? OFFSET ?",
        (account_id(viewer), *arguments, limit, offset),
    )
    response.headers["Cache-Control"] = "no-store"
    return {"items": tiered(rows, _summary, "owner_id"), "total": count}


@router.post("", status_code=201)
def create_group(payload: GroupInput, db: Db, member: Member):
    ident, at = uuid4().hex, now()
    db.execute("BEGIN IMMEDIATE")
    db.execute(
        "INSERT INTO study_groups (id, owner_handle, name, description, visibility, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ident, member.handle, payload.name, payload.description, payload.visibility, at, at),
    )
    db.execute(
        "INSERT INTO study_group_members (group_id, account_id, handle, role, joined_at)"
        " VALUES (?, ?, ?, 'owner', ?)",
        (ident, member.account_id, member.handle, at),
    )
    return _detail(db, _group(db, ident, member), member)


@router.get("/counts")
def group_counts(db: Db, member: Member, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return dict(db.execute(
        "SELECT (SELECT count(*) FROM study_group_members WHERE account_id=?) AS mine, "
        "(SELECT count(*) FROM study_group_invitations WHERE account_id=? AND status='pending') AS invitations",
        (member.account_id, member.account_id),
    ).fetchone())


@router.get("/invitations")
def invitations(db: Db, member: Member):
    rows = db.execute(
        "SELECT i.id, i.group_id, i.created_at, i.status, i.inviter_account_id, i.inviter_handle, g.name AS group_name "
        "FROM study_group_invitations AS i JOIN study_groups AS g ON g.id = i.group_id "
        "WHERE i.account_id = ? AND i.status = 'pending' ORDER BY i.created_at DESC, i.id DESC LIMIT 100",
        (member.account_id,),
    )
    return {"items": tiered(rows, lambda row: marked_row(row, "inviter_handle", "inviter_account_id"), "inviter_account_id")}


@router.post("/invitations/{invitation_id}")
def decide_invite(invitation_id: GroupId, payload: InviteDecision, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    row = db.execute(
        "SELECT group_id, status FROM study_group_invitations WHERE id = ? AND account_id = ?",
        (invitation_id, member.account_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, detail="그룹 초대를 찾을 수 없습니다.")
    status = "accepted" if payload.decision == "accept" else "declined"
    if row["status"] not in {"pending", status}:
        raise HTTPException(409, detail="이미 처리한 그룹 초대입니다.")
    if row["status"] == "pending":
        if status == "accepted":
            _add_member(db, row["group_id"], member)
        db.execute("UPDATE study_group_invitations SET status = ? WHERE id = ?", (status, invitation_id))
    return {"group_id": row["group_id"], "status": status}


def _add_member(db: Connection, group_id: str, member: ProblemsUser) -> None:
    db.execute(
        "INSERT INTO study_group_members (group_id, account_id, handle, role, joined_at)"
        " VALUES (?, ?, ?, 'member', ?) ON CONFLICT(group_id, account_id) DO NOTHING",
        (group_id, member.account_id, member.handle, now()),
    )


@router.get("/{group_id}")
def get_group(group_id: GroupId, db: Db, viewer: Viewer, response: Response):
    db.execute("BEGIN")
    response.headers["Cache-Control"] = "no-store"
    return _detail(db, _group(db, group_id, viewer), viewer)


@router.put("/{group_id}")
def update_group(group_id: GroupId, payload: GroupInput, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    _group(db, group_id, member, {"owner"})
    db.execute(
        "UPDATE study_groups SET name = ?, description = ?, visibility = ?, updated_at = ? WHERE id = ?",
        (payload.name, payload.description, payload.visibility, now(), group_id),
    )
    return _detail(db, _group(db, group_id, member), member)


@router.delete("/{group_id}", status_code=204)
def delete_group(group_id: GroupId, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    _group(db, group_id, member, {"owner"})
    db.execute("UPDATE workbooks SET group_id = NULL, visibility = 'private' WHERE group_id = ?", (group_id,))
    db.execute("DELETE FROM study_groups WHERE id = ?", (group_id,))
    return Response(status_code=204)


@router.post("/{group_id}/join")
def join_group(group_id: GroupId, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    _group(db, group_id, member)
    _add_member(db, group_id, member)
    db.execute(
        "UPDATE study_group_invitations SET status = 'accepted' WHERE group_id = ? AND account_id = ? AND status = 'pending'",
        (group_id, member.account_id),
    )
    return _detail(db, _group(db, group_id, member), member)


def _queue_invite(invitation, target, group, inviter):
    recipient = target.get("email")
    if not recipient or target.get("suspended"):
        return False
    link = "https://problems.zoj.kr/problems/groups?scope=invitations"
    # Only the public group id is shareable. Membership still requires an
    # authenticated decision on the recipient's existing invitation.
    if group["visibility"] == "public":
        link += "&group=" + group["id"]
    name = " ".join(group["name"].split())
    message = f"@{inviter} 님이 ‘{name}’ 그룹에 초대했습니다."
    tip = "ZOJ 문제집의 받은 초대에서 수락하거나 거절할 수 있습니다."
    try:
        receipt = sso.call("mail", {
            "delivery_id": "group-invite-" + invitation["id"],
            "recipient": recipient,
            "subject": "[ZOJ 문제집] 그룹 초대가 도착했습니다",
            "body_text": f"{message}\n{tip}\n\n받은 초대 보기\n{link}",
            "body_html": (
                '<main style="max-width:520px;margin:24px auto;color:#17223b;font:16px/1.7 sans-serif">'
                '<strong style="color:#5046df">ZOJ 문제집</strong><h2>그룹 초대가 도착했습니다</h2>'
                f'<p>{escape(message)}</p><p>{tip}</p>'
                f'<a href="{escape(link, quote=True)}" style="display:inline-block;padding:10px 18px;background:#5046df;'
                'color:white;border-radius:10px;text-decoration:none">받은 초대 보기</a></main>'
            ),
        })
        return receipt.get("status") in {"queued", "sending", "sent", "delivered"}
    except HTTPException:
        return False


@router.post("/{group_id}/invitations")
def invite(group_id: GroupId, payload: GroupInvite, db: Db, member: Member):
    _group(db, group_id, member, MANAGERS)
    if "@" in payload.identifier:
        try:
            email = str(EMAIL.validate_python(payload.identifier))
        except ValidationError as error:
            raise HTTPException(422, detail="올바른 이메일을 입력해 주세요.") from error
        target = sso.call("accounts/by-email", {"email": email})
    else:
        target = sso.call("accounts/by-handle", {"handle": payload.identifier.lower()})
    if not isinstance(target.get("account_id"), str) or not isinstance(target.get("handle"), str) or not target["handle"]:
        raise HTTPException(404, detail="아이디를 등록한 ZOJ 계정을 찾을 수 없습니다.")
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, MANAGERS)
    if db.execute(
        "SELECT 1 FROM study_group_members WHERE group_id = ? AND account_id = ?", (group_id, target["account_id"]),
    ).fetchone():
        raise HTTPException(409, detail="이미 그룹에 가입한 계정입니다.")
    changed = db.execute(
        "INSERT INTO study_group_invitations (id, group_id, account_id, target_handle, inviter_handle, inviter_account_id, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?) ON CONFLICT(group_id, account_id) DO UPDATE "
        "SET id = excluded.id, target_handle = excluded.target_handle, inviter_handle = excluded.inviter_handle, "
        "inviter_account_id = excluded.inviter_account_id, "
        "status = 'pending', created_at = excluded.created_at WHERE study_group_invitations.status != 'pending'",
        (uuid4().hex, group_id, target["account_id"], target["handle"], member.handle, member.account_id, now()),
    )
    invitation = dict(db.execute(
        "SELECT id, target_handle, status FROM study_group_invitations WHERE group_id = ? AND account_id = ?",
        (group_id, target["account_id"]),
    ).fetchone())
    # Send only after committing. The SSO queue retries delivery with the same ID.
    db.commit()
    if changed.rowcount:
        invitation["mail_queued"] = _queue_invite(invitation, target, group, member.handle)
    else:
        invitation["mail_queued"] = None
    return invitation


@router.delete("/{group_id}/invitations/{invitation_id}", status_code=204)
def cancel_invitation(group_id: GroupId, invitation_id: GroupId, db: Db, member: Member):
    # Serialize with accept, decline, direct join and re-invitation. Old IDs
    # must never revoke a replacement invitation or remove an accepted member.
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, ROLES)
    row = db.execute(
        "SELECT status, inviter_account_id FROM study_group_invitations WHERE group_id=? AND id=?",
        (group_id, invitation_id),
    ).fetchone()
    if row is None or (group["role"] != "owner" and row["inviter_account_id"] != member.account_id):
        raise HTTPException(404, detail="취소할 수 있는 초대를 찾을 수 없습니다.")
    if row["status"] != "pending":
        raise HTTPException(409, detail="이미 응답한 초대는 취소할 수 없습니다.")
    db.execute("DELETE FROM study_group_invitations WHERE group_id=? AND id=? AND status='pending'",
               (group_id, invitation_id))


@router.delete("/{group_id}/members/me", status_code=204)
def leave_group(group_id: GroupId, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, ROLES)
    if group["role"] == "owner":
        raise HTTPException(409, detail="그룹 소유자는 그룹을 나갈 수 없습니다.")
    db.execute("DELETE FROM study_group_members WHERE group_id = ? AND account_id = ?", (group_id, member.account_id))
    return Response(status_code=204)


def _member(db: Connection, group_id: str, handle: str) -> Row:
    rows = db.execute(
        "SELECT account_id, role, handle FROM study_group_members WHERE group_id = ? AND lower(handle) = lower(?) LIMIT 2",
        (group_id, handle),
    ).fetchall()
    if len(rows) != 1:
        raise HTTPException(404, detail="그룹 멤버를 찾을 수 없습니다.")
    return rows[0]


@router.delete("/{group_id}/members/{handle}", status_code=204)
def remove_member(group_id: GroupId, handle: Annotated[str, Path(min_length=1, max_length=24)], db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, MANAGERS)
    target = _member(db, group_id, handle)
    if target["role"] == "owner" or (group["role"] == "admin" and target["role"] != "member"):
        raise HTTPException(403, detail="이 멤버를 내보낼 권한이 없습니다.")
    db.execute("DELETE FROM study_group_members WHERE group_id = ? AND account_id = ?", (group_id, target["account_id"]))
    return Response(status_code=204)


@router.put("/{group_id}/members/{handle}/ownership")
def transfer_ownership(group_id: GroupId, handle: Annotated[str, Path(min_length=1, max_length=24)], db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    _group(db, group_id, member, {"owner"})
    target = _member(db, group_id, handle)
    if target["role"] == "owner":
        raise HTTPException(409, detail="이미 그룹장입니다.")
    db.execute("UPDATE study_group_members SET role='member' WHERE group_id=? AND account_id=?",
               (group_id, member.account_id))
    db.execute("UPDATE study_group_members SET role='owner' WHERE group_id=? AND account_id=?",
               (group_id, target["account_id"]))
    db.execute("UPDATE study_groups SET owner_handle=?, updated_at=? WHERE id=?",
               (target["handle"], now(), group_id))
    return _detail(db, _group(db, group_id, member), member)


@router.put("/{group_id}/members/{handle}/role")
def update_role(
    group_id: GroupId, handle: Annotated[str, Path(min_length=1, max_length=24)],
    payload: MemberRole, db: Db, member: Member,
):
    db.execute("BEGIN IMMEDIATE")
    _group(db, group_id, member, {"owner"})
    target = _member(db, group_id, handle)
    if target["role"] == "owner":
        raise HTTPException(403, detail="소유자 권한은 변경할 수 없습니다.")
    db.execute(
        "UPDATE study_group_members SET role = ? WHERE group_id = ? AND account_id = ?",
        (payload.role, group_id, target["account_id"]),
    )
    return _detail(db, _group(db, group_id, member), member)


def _group_workbook(db: Connection, group_id: str, workbook_id: str) -> Row:
    workbook = db.execute(
        "SELECT created_at FROM workbooks WHERE id = ? AND group_id = ?", (workbook_id, group_id),
    ).fetchone()
    if workbook is None:
        raise HTTPException(404, detail="그룹 문제셋을 찾을 수 없습니다.")
    return workbook


def _workbook_progress(db: Connection, group_id: str, workbook_id: str, starts_at: str, ends_at: str | None = None) -> dict:
    count = db.execute(
        "SELECT COUNT(*) FROM workbook_problems AS wp JOIN publications AS p ON p.id = wp.problem_id "
        "WHERE wp.workbook_id = ? AND p.status = 'approved'", (workbook_id,),
    ).fetchone()[0]
    rows = db.execute(
        f"""
        SELECT m.account_id, m.handle, COUNT(DISTINCT s.problem_id) AS attempted_count,
               COUNT(DISTINCT s.problem_id) FILTER (WHERE s.status = 'accepted') AS solved_count,
               MAX(s.created_at) AS last_activity_at
        FROM study_group_members AS m
        LEFT JOIN submissions AS s ON s.account_id = m.account_id
            AND s.created_at >= MAX(m.joined_at, ?)
            AND (? IS NULL OR s.created_at < ?)
            AND s.status IN {statistics.JUDGED_SQL}
            AND s.problem_id IN (
                SELECT p.id FROM workbook_problems AS wp JOIN publications AS p ON p.id = wp.problem_id
                WHERE wp.workbook_id = ? AND p.status = 'approved'
            )
        WHERE m.group_id = ?
        GROUP BY m.account_id, m.handle
        ORDER BY solved_count DESC, attempted_count DESC, m.handle
        """, (starts_at, ends_at, ends_at, workbook_id, group_id),
    )
    return {"problem_count": count, "items": tiered(rows, marked_row, "account_id")}


@router.get("/{group_id}/workbooks/{workbook_id}/progress")
def progress(group_id: GroupId, workbook_id: GroupId, db: Db, member: Member):
    db.execute("BEGIN")
    _group(db, group_id, member, ROLES)
    workbook = _group_workbook(db, group_id, workbook_id)
    return _workbook_progress(db, group_id, workbook_id, workbook["created_at"])


PRACTICE_SELECTION = """
SELECT p.*, w.title AS workbook_title
FROM study_group_practices AS p JOIN workbooks AS w ON w.id = p.workbook_id AND w.group_id = p.group_id
WHERE p.group_id = ?
"""


def _practice(db: Connection, group_id: str, practice_id: str) -> Row:
    row = db.execute(PRACTICE_SELECTION + " AND p.id = ?", (group_id, practice_id)).fetchone()
    if row is None:
        raise HTTPException(404, detail="그룹 연습을 찾을 수 없습니다.")
    return row


def _practice_summary(row: Row, group: Row, at: str) -> dict:
    if at < row["starts_at"]:
        state = "scheduled"
    elif at < row["ends_at"]:
        state = "running"
    else:
        state = "ended"
    return {
        **{key: row[key] for key in ("id", "workbook_id", "workbook_title", "name", "starts_at", "ends_at", "created_at")},
        "state": state, "can_manage": group["role"] in MANAGERS,
    }


def _practice_detail(db: Connection, row: Row, group: Row) -> dict:
    return {
        **_practice_summary(row, group, now()),
        "progress": _workbook_progress(db, group["id"], row["workbook_id"], row["starts_at"], row["ends_at"]),
    }


@router.get("/{group_id}/practices")
def list_practices(group_id: GroupId, db: Db, member: Member, limit: PageLimit = 20, offset: Offset = 0):
    db.execute("BEGIN")
    group = _group(db, group_id, member, ROLES)
    count = db.execute("SELECT COUNT(*) FROM (" + PRACTICE_SELECTION + ")", (group_id,)).fetchone()[0]
    rows = db.execute(PRACTICE_SELECTION + " ORDER BY p.starts_at DESC, p.id DESC LIMIT ? OFFSET ?", (group_id, limit, offset))
    at = now()
    return {"items": [_practice_summary(row, group, at) for row in rows], "total": count}


@router.post("/{group_id}/practices", status_code=201)
def create_practice(group_id: GroupId, payload: PracticeInput, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, MANAGERS)
    _group_workbook(db, group_id, payload.workbook_id)
    ident, at = uuid4().hex, now()
    db.execute(
        "INSERT INTO study_group_practices (id, group_id, workbook_id, name, starts_at, ends_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (ident, group_id, payload.workbook_id, payload.name, payload.starts_at.isoformat(), payload.ends_at.isoformat(), at, at),
    )
    return _practice_detail(db, _practice(db, group_id, ident), group)


@router.get("/{group_id}/practices/{practice_id}")
def get_practice(group_id: GroupId, practice_id: GroupId, db: Db, member: Member):
    db.execute("BEGIN")
    group = _group(db, group_id, member, ROLES)
    return _practice_detail(db, _practice(db, group_id, practice_id), group)


@router.put("/{group_id}/practices/{practice_id}")
def update_practice(group_id: GroupId, practice_id: GroupId, payload: PracticeInput, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, MANAGERS)
    _practice(db, group_id, practice_id)
    _group_workbook(db, group_id, payload.workbook_id)
    db.execute(
        "UPDATE study_group_practices SET workbook_id = ?, name = ?, starts_at = ?, ends_at = ?, updated_at = ? "
        "WHERE group_id = ? AND id = ?",
        (payload.workbook_id, payload.name, payload.starts_at.isoformat(), payload.ends_at.isoformat(), now(), group_id, practice_id),
    )
    return _practice_detail(db, _practice(db, group_id, practice_id), group)


@router.delete("/{group_id}/practices/{practice_id}", status_code=204)
def delete_practice(group_id: GroupId, practice_id: GroupId, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    _group(db, group_id, member, MANAGERS)
    _practice(db, group_id, practice_id)
    db.execute("DELETE FROM study_group_practices WHERE group_id = ? AND id = ?", (group_id, practice_id))
    return Response(status_code=204)


def _post(row: Row, group: Row, member: ProblemsUser) -> dict:
    author = row["author_account_id"] == member.account_id
    return {
        **badge(row["author_account_id"], row["author_handle"]),
        **{key: row[key] for key in ("id", "title", "body", "author_handle", "created_at", "edited_at")},
        "can_edit": author, "can_delete": author or group["role"] in MANAGERS,
    }


def _board_post(db: Connection, group_id: str, post_id: str) -> Row:
    row = db.execute("SELECT * FROM study_group_posts WHERE id = ? AND group_id = ?", (post_id, group_id)).fetchone()
    if row is None:
        raise HTTPException(404, detail="그룹 게시글을 찾을 수 없습니다.")
    return row


@router.get("/{group_id}/posts")
def list_posts(group_id: GroupId, db: Db, member: Member, limit: PageLimit = 20, offset: Offset = 0):
    db.execute("BEGIN")
    group = _group(db, group_id, member, ROLES)
    count = db.execute("SELECT COUNT(*) FROM study_group_posts WHERE group_id = ?", (group_id,)).fetchone()[0]
    rows = db.execute(
        "SELECT * FROM study_group_posts WHERE group_id = ? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        (group_id, limit, offset),
    )
    return {"items": tiered(rows, lambda row: _post(row, group, member)), "total": count}


@router.post("/{group_id}/posts", status_code=201)
def create_post(group_id: GroupId, payload: BoardPost, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, ROLES)
    post_id = uuid4().hex
    db.execute(
        "INSERT INTO study_group_posts (id, group_id, author_account_id, author_handle, title, body, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (post_id, group_id, member.account_id, member.handle, payload.title, payload.body, now()),
    )
    return with_tier(_post(_board_post(db, group_id, post_id), group, member), member.account_id)


@router.put("/{group_id}/posts/{post_id}")
def update_post(group_id: GroupId, post_id: GroupId, payload: BoardPost, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, ROLES)
    post = _board_post(db, group_id, post_id)
    if post["author_account_id"] != member.account_id:
        raise HTTPException(403, detail="글을 작성한 멤버만 수정할 수 있습니다.")
    db.execute("UPDATE study_group_posts SET title = ?, body = ?, edited_at = ? WHERE id = ?",
               (payload.title, payload.body, now(), post_id))
    return with_tier(_post(_board_post(db, group_id, post_id), group, member), member.account_id)


@router.delete("/{group_id}/posts/{post_id}", status_code=204)
def delete_post(group_id: GroupId, post_id: GroupId, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, ROLES)
    row = _board_post(db, group_id, post_id)
    if not _post(row, group, member)["can_delete"]:
        raise HTTPException(403, detail="게시글을 지울 권한이 없습니다.")
    db.execute("DELETE FROM study_group_posts WHERE id = ?", (post_id,))
    return Response(status_code=204)


def _comment(row: Row, group: Row, member: ProblemsUser) -> dict:
    return {
        **badge(row["author_account_id"], row["author_handle"]),
        **{key: row[key] for key in ("id", "body", "author_handle", "created_at")},
        "can_delete": row["author_account_id"] == member.account_id or group["role"] in MANAGERS,
    }


@router.get("/{group_id}/posts/{post_id}/comments")
def list_comments(group_id: GroupId, post_id: GroupId, db: Db, member: Member, limit: PageLimit = 20, offset: Offset = 0):
    db.execute("BEGIN")
    group = _group(db, group_id, member, ROLES)
    _board_post(db, group_id, post_id)
    total = db.execute("SELECT COUNT(*) FROM study_group_comments WHERE post_id = ?", (post_id,)).fetchone()[0]
    rows = db.execute("SELECT * FROM study_group_comments WHERE post_id = ? ORDER BY created_at, id LIMIT ? OFFSET ?",
                      (post_id, limit, offset))
    return {"items": tiered(rows, lambda row: _comment(row, group, member)), "total": total}


@router.post("/{group_id}/posts/{post_id}/comments", status_code=201)
def create_comment(group_id: GroupId, post_id: GroupId, payload: BoardComment, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, ROLES)
    _board_post(db, group_id, post_id)
    row = db.execute(
        "INSERT INTO study_group_comments (id, post_id, author_account_id, author_handle, body, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?) RETURNING *",
        (uuid4().hex, post_id, member.account_id, member.handle, payload.body, now()),
    ).fetchone()
    return with_tier(_comment(row, group, member), member.account_id)


@router.delete("/{group_id}/posts/{post_id}/comments/{comment_id}", status_code=204)
def delete_comment(group_id: GroupId, post_id: GroupId, comment_id: GroupId, db: Db, member: Member):
    db.execute("BEGIN IMMEDIATE")
    group = _group(db, group_id, member, ROLES)
    _board_post(db, group_id, post_id)
    row = db.execute("SELECT * FROM study_group_comments WHERE id = ? AND post_id = ?", (comment_id, post_id)).fetchone()
    if row is None:
        raise HTTPException(404, detail="댓글을 찾을 수 없습니다.")
    if not _comment(row, group, member)["can_delete"]:
        raise HTTPException(403, detail="댓글을 지울 권한이 없습니다.")
    db.execute("DELETE FROM study_group_comments WHERE id = ?", (comment_id,))
    return Response(status_code=204)
