"""One-use handoffs from the authenticated author or management page to Editor."""

import hashlib
import re
import secrets
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import core_admin, management, publication_updates as updates, publications
from .admin_access import AdminActor, require
from .auth import ProblemsUser, require_problems_user
from .db import connect

router = APIRouter()
EXPORT = "/editor/problems/export"
TTL = 300


class Source(BaseModel):
    kind: Literal["published", "review", "revision"]
    reference: str = Field(max_length=32, pattern=r"^[0-9a-f]+$")


def source(db, kind, reference):
    if kind == "revision":
        row = updates._find(db, reference)
    else:
        if not re.fullmatch(r"[1-9][0-9]{0,18}", reference) or int(reference) > 2**63 - 1:
            raise HTTPException(422, "문제 번호를 확인해 주세요.")
        row = publications.find_problem(db, int(reference), reviewed=kind == "review")
    if kind in ("review", "revision") and row["status"] not in ("pending", "changes_requested"):
        raise HTTPException(409, "검토 중인 요청만 열 수 있습니다.")
    return row


def allowed(kind, permissions):
    if "problems.judge.view" not in permissions:
        return False
    if kind == "published":
        return bool(updates.UPDATE_SCOPE.intersection(permissions))
    return "problems.review.view" in permissions


def issue(db, actor_id, mode, reference, row):
    token = secrets.token_hex(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    expires = int(time.time()) + TTL
    revision = (row["revision_number"] or 1) if mode in ("published", "author") else row["source_revision"]
    db.execute("DELETE FROM editor_transfers WHERE expires_at <= ?", (int(time.time()),))
    db.execute("INSERT INTO editor_transfers VALUES (?,?,?,?,?,?,?)",
               (digest, actor_id, mode, reference, revision, row["digest"], expires))
    return {"token": token}


@router.post("/internal/core-admin/problems/editor-transfer", dependencies=[Depends(core_admin.require_core_admin)])
def operator_transfer(body: Source, db: publications.Db,
                      actor: Annotated[AdminActor, Depends(require("problems.judge.view"))]):
    if not allowed(body.kind, actor.permissions):
        raise HTTPException(403, "에디터로 가져올 권한이 없습니다.")
    row = source(db, body.kind, body.reference)
    return {"data": issue(db, actor.account_id, body.kind, body.reference, row)}


@router.post("/problems/{problem_id}/editor-transfer")
def author_transfer(problem_id: publications.ProblemId, db: publications.Db, response: Response,
                    viewer: Annotated[ProblemsUser, Depends(require_problems_user)]):
    response.headers["Cache-Control"] = "private, no-store"
    row = publications.find_problem(db, problem_id)
    if not publications.owns_source(row, viewer.account_id):
        raise HTTPException(403, "직접 공개한 문제만 가져올 수 있습니다.")
    return issue(db, viewer.account_id, "author", str(problem_id), row)


def redeem(email, digest):
    author = publications.publishing_account(email)
    access = updates.author_access(author)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        ticket = db.execute("SELECT * FROM editor_transfers WHERE token_hash=? AND actor_id=? AND expires_at>?",
                            (digest, author["account_id"], int(time.time()))).fetchone()
        if not ticket:
            raise HTTPException(403, "같은 계정으로 원래 화면에서 다시 열어 주세요. 전송 링크는 5분간 한 번만 유효합니다.")
        kind, ref = ticket["kind"], ticket["reference"]
        row = source(db, kind, ref)
        if kind == "author":
            if not publications.owns_source(row, author["account_id"]):
                raise HTTPException(403, "문제 작성자 권한이 변경되었습니다.")
        elif not access.get("can_access_admin") or not allowed(kind, access.get("permissions", [])):
            raise HTTPException(403, "에디터로 가져올 권한이 변경되었습니다.")
        revision = None
        if kind in ("author", "published"):
            revision = management.current(db, int(ref))
        if ticket["digest"] != row["digest"] or (revision and ticket["revision"] != revision["number"]):
            raise HTTPException(409, "문제가 변경되었습니다. 최신 버전에서 다시 열어 주세요.")
        db.execute("DELETE FROM editor_transfers WHERE token_hash=?", (digest,))
    if revision:
        response = management.current_package(revision, ref)
        kind = "published"
    else:
        response = FileResponse(publications.archive_path(row["digest"]), media_type="application/zip")
    response.headers.update({"X-ZOJ-Source": kind, "X-ZOJ-Reference": ref,
                             "X-ZOJ-Revision": str(ticket["revision"]), "Cache-Control": "private, no-store"})
    return response


@router.post(EXPORT)
async def export_package(request: Request, auth=Depends(publications.signed_editor)):
    email, digest = auth
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 64:
            raise HTTPException(413, "전송 키를 확인해 주세요.")
        body.extend(chunk)
    if not re.fullmatch(b"[a-f0-9]{64}", body) or hashlib.sha256(body).hexdigest() != digest:
        raise HTTPException(401, "전송 키가 일치하지 않습니다.")
    if not publications.UPLOADS.acquire(blocking=False):
        raise HTTPException(429, "다른 전송을 처리 중입니다. 잠시 후 다시 열어 주세요.")
    try:
        return await run_in_threadpool(redeem, email, digest)
    finally:
        publications.UPLOADS.release()
