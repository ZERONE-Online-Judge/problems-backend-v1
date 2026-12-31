"""Private, session-authorized management of stable published problems."""

import asyncio
from contextlib import ExitStack
from .temporary_workspaces import directory as temporary_directory
import codecs
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Annotated, Literal
from uuid import uuid4
from urllib.parse import quote
import zipfile
from .package_reader import open_package

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from . import attribution, catalog_algorithms, core_admin, core_judge, difficulty_admin, publications, rejudging, revisions
from .catalog_sources import source_label
from .operator_badges import change_actor
from .revision_history import compare
from .community_visibility import community_db, problem_contributors
from .admin_access import AdminActor, require
from .config import settings
from .db import connect, now


router = APIRouter(prefix="/internal/core-admin/problems", dependencies=[Depends(core_admin.require_core_admin)])
log = logging.getLogger(__name__)
Db = publications.Db
Pid = publications.ProblemId
Content = Annotated[AdminActor, Depends(require("problems.content.view"))]
ContentWrite = Annotated[AdminActor, Depends(require("problems.content.update"))]
Judge = Annotated[AdminActor, Depends(require("problems.judge.view"))]
JudgeWrite = Annotated[AdminActor, Depends(require("problems.judge.update"))]
Summary = Annotated[AdminActor, Depends(require("problems.content.view", "problems.judge.view", "problems.content.update", "problems.judge.update", "problems.rejudge", any_of=True))]
ListView = Annotated[AdminActor, Depends(require("problems.content.view", "problems.judge.view", any_of=True))]
Receipt = Annotated[AdminActor, Depends(require("problems.judge.view", "problems.judge.update", any_of=True))]
Rejudge = Annotated[AdminActor, Depends(require("problems.rejudge"))]
JOB_ID = re.compile(r"[a-f0-9]{32}")
SLOT = re.compile(r"[a-z0-9_-]{1,64}")
MAX_FILE = 128 * 1024**2
PREVIEW = 256 * 1024


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StatementChange(Strict):
    expected_revision: int = Field(ge=1,strict=True)
    reason: str = Field(min_length=1, max_length=2000)
    changes: dict


class ProposalCreate(StatementChange):
    kind: Literal["package", "judge", "testcase"]
    changes: dict = Field(default_factory=dict)
    preserve_statement: bool = Field(default=True,strict=True)


class Apply(Strict):
    expected_revision: int = Field(ge=1,strict=True)
    reason: str = Field(min_length=1, max_length=2000)


@router.post("/{problem_id}/rejudge",status_code=202)
def rejudge(problem_id: Pid, body: Apply, db: Db, actor: Rejudge):
    identifier = rejudging.enqueue(db,problem_id,expected_revision=body.expected_revision,actor=actor.account_id,reason=body.reason)
    db.commit()
    return {"data":rejudging.receipt(db,identifier)}


@router.get("/{problem_id}/rejudge/{request_id}")
def rejudge_receipt(problem_id: Pid, request_id: str, db: Db, actor: Rejudge):
    if not JOB_ID.fullmatch(request_id):
        raise HTTPException(404,"재채점 요청을 찾을 수 없습니다.")
    row = db.execute("SELECT actor FROM rejudge_requests WHERE id=? AND problem_id=?", (request_id,problem_id)).fetchone()
    if not row:
        raise HTTPException(404,"재채점 요청을 찾을 수 없습니다.")
    if row["actor"]!=actor.account_id and "problems.judge.view" not in actor.permissions:
        raise HTTPException(403,"본인의 재채점 요청만 조회할 수 있습니다.")
    return {"data":rejudging.receipt(db,request_id)}


def revision_metadata(row):
    source = json.loads(row["source"])
    package_source = source.get("package_source") or {}
    return {"id": str(row["id"]), "number": row["number"], "created_at": row["created_at"],
            "actor": row["actor"], "reason": row["reason"], "source": source,
            "kind": package_source.get("kind", "initial" if row["number"]==1 else "statement")}


def current(db, problem_id):
    publications.find_problem(db, problem_id)
    return revisions.ensure_current_revision(db, problem_id)


def summary(row):
    return {"id": str(row["id"]), "title": row["title"], "revision": row["revision_number"] or 1,
            "revision_id": str(row["current_revision_id"]) if row["current_revision_id"] is not None else None,
            "updated_at": row["revision_created_at"] or row["requested_at"],
            "source_kind": row["source_kind"], "author_name": row["author_name"], "status": row["status"]}


@router.get("")
def listing(db: Db, actor: ListView, q: str = Query(default="", max_length=200),
            limit: int = Query(default=30, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    values = ("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%", q)
    clause = "status='approved' AND (title LIKE ? ESCAPE '\\' OR CAST(id AS TEXT)=?)"
    if q.startswith("@"):
        clause, values = "status='approved' AND author_name = ? COLLATE NOCASE", (q[1:].strip(),)
    elif not q:
        clause, values = "status='approved'", ()
    db.execute("BEGIN")
    rows = db.execute(f"SELECT {publications.SUMMARY_COLUMNS} FROM publications p WHERE {clause} "
                      "ORDER BY id LIMIT ? OFFSET ?", (*values, limit, offset)).fetchall()
    count = db.execute(f"SELECT count(*) FROM publications WHERE {clause}", values).fetchone()[0]
    fields = publications.summary_fields_for(db, rows)
    items = [{**summary(row), "source_label": publications.card_label(row, fields[row["id"]])} for row in rows]
    return {"data": {"items": items, "total": count}}


@router.get("/lookup")
def lookup(db: Db, actor: Summary, q: str = Query(default="", max_length=200),
           problem_id: int | None = Query(default=None, ge=1)):
    if problem_id is not None:
        return {"data": summary(publications.find_problem(db, problem_id))}
    rows = db.execute(f"SELECT {publications.SUMMARY_COLUMNS} FROM publications p WHERE status='approved' "
                      "AND (CAST(id AS TEXT)=? OR title=?) LIMIT 20", (q, q)).fetchall()
    return {"data": {"items": [summary(row) for row in rows]}}


@router.get("/difficulty")
def difficulty_report(db: Db, actor: Content, q: str = Query(default="", max_length=200),
                      state: Literal["all","confirmed","provisional","unrated"] = "all",
                      response: Literal["all","rated","none"] = "all",
                      order: Literal["id","votes","recent"] = "id",
                      limit: int = Query(default=30, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    return {"data": difficulty_admin.listing(db, q, state, response, order, limit, offset)}


@router.get("/difficulty/{problem_id}")
def difficulty_detail(problem_id: Pid, db: Db, actor: Content,
                      limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    return {"data": difficulty_admin.detail(db, problem_id, limit, offset)}


@router.get("/{problem_id}")
def detail(problem_id: Pid, db: Db, actor: Content):
    revision = current(db, problem_id)
    row = publications.find_problem(db, problem_id)
    document = json.loads(revision["document"])
    attribution.separate(document)
    return {"data": {**summary(row), "document": document, "original_label": source_label(row, document),
                     "revision_detail": revision_metadata(revision)}}


@router.get("/{problem_id}/statement")
def statement(problem_id: Pid, db: Db, actor: Content):
    result = detail(problem_id, db, actor)
    community_db(db)
    result["data"]["reports"] = problem_contributors(db, problem_id, include_posts=True)
    return result


@router.patch("/{problem_id}/statement")
def update_statement(problem_id: Pid, body: StatementChange, db: Db, actor: ContentWrite):
    row = revisions.update_statement(db, problem_id, expected_revision=body.expected_revision,
                changes=body.changes, actor=actor.account_id, reason=body.reason)
    db.commit()
    return {"data": {**summary(publications.find_problem(db, problem_id)), "revision_detail": revision_metadata(row)}}


@router.get("/{problem_id}/judge")
def judge(problem_id: Pid, db: Db, actor: Judge):
    revision = current(db, problem_id)
    document = json.loads(revision["document"])
    spec = json.loads(revision["judge_spec"])
    return {"data": {**summary(publications.find_problem(db, problem_id)),
                     "document": {key: document.get(key) for key in ("time_limit_ms","memory_limit_mb","languages")},
                     "judge": spec, "revision_detail": revision_metadata(revision)}}


def files_for(revision):
    spec = json.loads(revision["judge_spec"])
    result = {}
    for case in spec["testcases"]:
        result[case["input_sha"]] = case["input"]
        result[case["answer_sha"]] = case["output"]
    result.update({item["sha256"]: item["path"] for item in spec["resources"]})
    return result


@router.get("/{problem_id}/testcases")
def testcases(problem_id: Pid, db: Db, actor: Judge,
              limit: int = Query(default=100,ge=1,le=1000), offset: int = Query(default=0,ge=0)):
    revision = current(db, problem_id)
    cases = json.loads(revision["judge_spec"])["testcases"]
    with open_package(publications.archive_path(revision["digest"])) as package:
        def item(case):
            value = {"index": case["index"]}
            for field, sha in (("input", "input_sha"),("output", "answer_sha")):
                value[field] = {"id": case[sha], "sha256": case[sha], "name": Path(case[field]).name,
                                "size": package.getinfo(case[field]).file_size}
            return value
        items = [item(case) for case in cases[offset:offset+limit]]
    return {"data": {"items": items, "total": len(cases), "revision": revision["number"]}}


@router.get("/{problem_id}/files/{file_id}")
def file(problem_id: Pid, file_id: str, db: Db, actor: Judge, preview: bool = False,
         revision: int | None = Query(default=None, ge=1)):
    selected = current(db, problem_id)
    if revision is not None:
        selected = db.execute("SELECT * FROM problem_revisions WHERE problem_id=? AND number=?", (problem_id,revision)).fetchone()
        if not selected:
            raise HTTPException(404, "파일 버전을 찾을 수 없습니다.")
    path = files_for(selected).get(file_id)
    if not path:
        raise HTTPException(404, "파일을 찾을 수 없습니다.")
    package_path = publications.archive_path(selected["digest"])
    with open_package(package_path) as package:
        info = package.getinfo(path)
        if info.file_size > MAX_FILE:
            raise HTTPException(413, "파일이 개별 파일 한도를 초과합니다.")
        if preview:
            with package.open(path) as source:
                content = source.read(PREVIEW+1)
            try:
                text = codecs.getincrementaldecoder("utf-8")("strict").decode(content[:PREVIEW], final=info.file_size<=PREVIEW)
                binary = "\0" in text
            except UnicodeDecodeError:
                text, binary = "", True
            return {"data": {"id": file_id, "size": info.file_size, "content": "" if binary else text,
                             "binary": binary, "truncated": info.file_size > PREVIEW}}
    def stream():
        with open_package(package_path) as package, package.open(path) as source:
            while chunk := source.read(1024**2):
                yield chunk
    return StreamingResponse(stream(), media_type="application/octet-stream", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(Path(path).name), "Content-Length": str(info.file_size)})


@router.get("/{problem_id}/revisions")
def history(problem_id: Pid, db: Db, actor: Annotated[AdminActor, Depends(require("problems.content.view", "problems.judge.view", any_of=True))],
            number: Annotated[int | None, Query(ge=2, le=2**31 - 1)] = None):
    current(db, problem_id)
    if number is not None:
        rows = db.execute("""SELECT document,judge_spec FROM problem_revisions
                              WHERE problem_id=? AND number IN (?,?) ORDER BY number""",
                          (problem_id, number - 1, number)).fetchall()
        if len(rows) != 2:
            raise HTTPException(404, "비교할 문제 버전이 없습니다.")
        return {"data": {"changes": compare(*rows, actor.permissions)}}
    original = db.execute("SELECT author_id,author_name FROM publications WHERE id=?", (problem_id,)).fetchone()
    requests = {row["applied_revision_id"]: row for row in db.execute(
        """SELECT id,author_id,author_name,applied_revision_id,source_revision FROM problem_update_requests
           WHERE problem_id=? AND status='approved' AND applied_revision_id != base_revision_id""", (problem_id,))}
    rows = db.execute("SELECT id,number,created_at,actor,reason,source FROM problem_revisions "
                      "WHERE problem_id=? ORDER BY number DESC", (problem_id,)).fetchall()
    items = []
    for row in rows:
        item = revision_metadata(row)
        item["actor"] = change_actor(row["actor"])
        request = requests.get(row["id"])
        if request:
            item["submitted_by"] = change_actor(request["author_id"], request["author_name"])
            item["source_revision"] = request["source_revision"]
            if "problems.review.view" in actor.permissions:
                item["request_id"] = request["id"]
        elif row["number"] == 1:
            item["registered_by"] = change_actor(original["author_id"], original["author_name"])
        items.append(item)
    return {"data": {"items": items}}


@router.get("/{problem_id}/package")
def download_package(problem_id: Pid, db: Db, actor: Judge, original: bool = False):
    problem = publications.find_problem(db, problem_id)
    revision = revisions.ensure_current_revision(db, problem_id)
    if original:
        return FileResponse(publications.archive_path(revision["digest"]), media_type="application/zip",
                            filename=f"problem-{problem_id}-r{revision['number']}-original.zoj.zip")
    return current_package(revision, problem)


def current_package(revision, problem):
    from .package_changes import build_candidate_package
    problem_id = problem["id"]
    algorithm_ids = catalog_algorithms.editor_algorithm_ids(problem)
    # Legacy catalog changes need not create a new document revision.
    tag_digest = hashlib.sha256(json.dumps(algorithm_ids).encode()).hexdigest()
    directory = settings.data_dir / "exports"
    directory.mkdir(mode=0o700, exist_ok=True)
    target = directory / f"v3-{revision['id']}-{revision['document_digest']}-{tag_digest}.zip"
    if not target.exists():
        with temporary_directory() as work:
            temporary = work/"export.zip"
            build_candidate_package(temporary, dict(revision), changes={}, uploaded_files={}, algorithm_ids=algorithm_ids)
            os.replace(temporary, target)
    return FileResponse(target, media_type="application/zip", filename=f"problem-{problem_id}-r{revision['number']}.zoj.zip")


def proposal_directory(proposal_id):
    if not JOB_ID.fullmatch(proposal_id):
        raise HTTPException(404, "변경 요청을 찾을 수 없습니다.")
    parent = settings.data_dir / "proposals"
    parent.mkdir(mode=0o700,exist_ok=True)
    directory = parent / proposal_id
    directory.mkdir(mode=0o700,exist_ok=True)
    return directory


def proposal_row(db, problem_id, proposal_id):
    if not JOB_ID.fullmatch(proposal_id):
        raise HTTPException(404, "변경 요청을 찾을 수 없습니다.")
    row = db.execute("SELECT * FROM problem_change_proposals WHERE id=? AND problem_id=?", (proposal_id,problem_id)).fetchone()
    if not row:
        raise HTTPException(404, "변경 요청을 찾을 수 없습니다.")
    return row


def receipt(row, db, actor=None):
    expected = db.execute("SELECT number FROM problem_revisions WHERE id=?", (row["expected_revision"],)).fetchone()[0]
    diff = json.loads(row["validated"]).get("diff") if row["validated"] else None
    if diff is not None and actor is not None and "problems.judge.view" not in actor.permissions:
        diff = {key: value for key,value in diff.items() if key in {"content_changed","judge_changed"}}
    return {"id": row["id"], "problem_id": str(row["problem_id"]), "expected_revision": expected,
            "kind": row["kind"], "status": row["status"], "reason": row["reason"], "actor": row["actor"],
            "created_at": row["created_at"], "updated_at": row["updated_at"], "error": row["error"],
            "applied_revision_id": str(row["applied_revision_id"]) if row["applied_revision_id"] else None,
            "diff": diff}


@router.post("/{problem_id}/proposals", status_code=201)
def create_proposal(problem_id: Pid, body: ProposalCreate, db: Db, actor: JudgeWrite):
    if not body.reason.strip():
        raise HTTPException(422, "변경 사유를 입력해 주세요.")
    allowed = {"time_limit_ms","memory_limit_mb","languages","language_resource_limits","subtasks","testcases"}
    if set(body.changes) - allowed or body.kind == "package" and body.changes:
        raise HTTPException(422, "지원하지 않는 변경 항목입니다.")
    revision = current(db, problem_id)
    if revision["number"] != body.expected_revision:
        raise HTTPException(409, "문제 버전이 변경되었습니다.")
    proposal_id = uuid4().hex
    timestamp = now()
    db.execute("""INSERT INTO problem_change_proposals(id,problem_id,expected_revision,kind,actor,reason,changes,
                  preserve_statement,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
               (proposal_id, problem_id, revision["id"], body.kind, actor.account_id, body.reason.strip(),
                json.dumps(body.changes), int(body.preserve_statement), "awaiting_upload" if body.kind=="package" else "draft", timestamp,timestamp))
    db.commit()
    return {"data": receipt(proposal_row(db,problem_id,proposal_id),db,actor)}


@router.get("/{problem_id}/proposals/{proposal_id}")
def get_proposal(problem_id: Pid, proposal_id: str, db: Db, actor: Receipt):
    row = proposal_row(db, problem_id, proposal_id)
    if "problems.judge.view" not in actor.permissions and row["actor"] != actor.account_id:
        raise HTTPException(403, "본인이 만든 변경 요청만 확인할 수 있습니다.")
    return {"data": receipt(row,db,actor)}


async def upload(request, problem_id, proposal_id, actor, *, slot=None):
    if slot is not None and not SLOT.fullmatch(slot):
        raise HTTPException(422, "파일 슬롯을 확인해 주세요.")
    if slot is None and request.headers.get("content-type", "").split(";")[0] != "application/zip":
        raise HTTPException(415, "ZOJ ZIP을 전송해 주세요.")
    if not publications.UPLOADS.acquire(blocking=False):
        raise HTTPException(429, "파일 전송을 처리 중입니다. 잠시 후 다시 시도해 주세요.")
    temporary = None
    stage = ExitStack()
    try:
        with connect() as db:
            row = proposal_row(db,problem_id,proposal_id)
            if row["actor"] != actor.account_id or row["status"] not in {"draft","awaiting_upload","uploaded","failed"}:
                raise HTTPException(409, "지금은 파일을 바꿀 수 없습니다.")
            if (slot is None) != (row["kind"] == "package"):
                raise HTTPException(422, "변경 요청에 맞는 파일을 전송해 주세요.")
        directory = proposal_directory(proposal_id)
        work = stage.enter_context(temporary_directory())
        with tempfile.NamedTemporaryFile(dir=work, delete=False) as destination:
            temporary = Path(destination.name)
            digest, size = hashlib.sha256(), 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > (MAX_FILE if slot is not None else publications.MAX_PACKAGE):
                    raise HTTPException(413, "개별 파일은 128 MiB, ZOJ ZIP은 2 GiB까지 전송할 수 있습니다.")
                digest.update(chunk)
                await run_in_threadpool(destination.write, chunk)
        checksum = digest.hexdigest()
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = proposal_row(db,problem_id,proposal_id)
            if row["actor"] != actor.account_id or row["status"] not in {"draft","awaiting_upload","uploaded","failed"}:
                raise HTTPException(409, "변경 요청 상태가 바뀌었습니다.")
            # Immutable upload blobs make a failed SQL commit leave an orphan,
            # never a row whose old hash points at newly overwritten bytes.
            target = directory / checksum
            if slot is not None:
                previous = db.execute("SELECT COALESCE(sum(size),0) FROM problem_proposal_files WHERE proposal_id=? AND slot!=?", (proposal_id,slot)).fetchone()[0]
                if previous + size > publications.MAX_PACKAGE:
                    raise HTTPException(413, "한 변경 요청의 업로드 자료는 합계 2 GiB까지 지원합니다.")
            os.replace(temporary,target)
            if slot is None:
                db.execute("UPDATE problem_change_proposals SET upload_digest=? WHERE id=?", (checksum,proposal_id))
            else:
                db.execute("INSERT INTO problem_proposal_files VALUES(?,?,?,?) ON CONFLICT(proposal_id,slot) DO UPDATE SET digest=excluded.digest,size=excluded.size",
                           (proposal_id,slot,checksum,size))
            db.execute("UPDATE problem_change_proposals SET status='uploaded',validated=NULL,error=NULL,updated_at=? WHERE id=?", (now(),proposal_id))
        with connect() as db:
            return {"data": receipt(proposal_row(db,problem_id,proposal_id),db,actor)}
    finally:
        try:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        finally:
            try:
                stage.close()
            finally:
                publications.UPLOADS.release()


@router.put("/{problem_id}/proposals/{proposal_id}/package")
async def upload_package(problem_id: Pid, proposal_id: str, request: Request, actor: JudgeWrite):
    return await upload(request,problem_id,proposal_id,actor)


@router.put("/{problem_id}/proposals/{proposal_id}/files/{slot}")
async def upload_file(problem_id: Pid, proposal_id: str, slot: str, request: Request, actor: JudgeWrite):
    return await upload(request,problem_id,proposal_id,actor,slot=slot)


@router.post("/{problem_id}/proposals/{proposal_id}/validate", status_code=202)
def validate_proposal(problem_id: Pid, proposal_id: str, db: Db, actor: JudgeWrite):
    db.execute("BEGIN IMMEDIATE")
    row = proposal_row(db,problem_id,proposal_id)
    if row["actor"] != actor.account_id:
        raise HTTPException(403, "본인이 만든 변경 요청만 검증할 수 있습니다.")
    if row["status"] in {"validating","validated"}:
        return {"data": receipt(row,db,actor)}
    if row["status"] not in {"draft","uploaded","failed"} or row["kind"] == "package" and not row["upload_digest"]:
        raise HTTPException(409, "검증할 자료를 먼저 전송해 주세요.")
    db.execute("UPDATE problem_change_proposals SET status='validating',attempts=0,lease_until=0,next_attempt_at=0,error=NULL,updated_at=? WHERE id=?", (now(),proposal_id))
    db.commit()
    return {"data": receipt(proposal_row(db,problem_id,proposal_id),db,actor)}


@router.post("/{problem_id}/proposals/{proposal_id}/apply")
def apply_proposal(problem_id: Pid, proposal_id: str, body: Apply, db: Db, actor: JudgeWrite):
    db.execute("BEGIN IMMEDIATE")
    row = proposal_row(db,problem_id,proposal_id)
    if "problems.judge.view" not in actor.permissions and row["actor"] != actor.account_id:
        raise HTTPException(403, "본인이 만든 변경 요청만 적용할 수 있습니다.")
    payload = json.loads(row["validated"]) if row["validated"] else None
    if row["status"] not in {"validated","applied"} or payload is None:
        raise HTTPException(409, "패키지 검증을 먼저 완료해 주세요.")
    if payload["diff"]["content_changed"] and "problems.content.update" not in actor.permissions:
        raise HTTPException(403, "지문 변경에는 지문 수정 권한도 필요합니다.")
    if row["status"] == "applied":
        revision = db.execute("SELECT * FROM problem_revisions WHERE id=?", (row["applied_revision_id"],)).fetchone()
        return {"data": {"id": str(problem_id), "revision_detail": revision_metadata(revision), "proposal_id": proposal_id}}
    expected = db.execute("SELECT number FROM problem_revisions WHERE id=?", (row["expected_revision"],)).fetchone()[0]
    if body.expected_revision != expected:
        raise HTTPException(409, "요청의 문제 버전을 확인해 주세요.")
    revision = revisions.replace_validated_package(db,problem_id,expected_revision=body.expected_revision,
        validated=payload["package"],digest=row["digest"],actor=actor.account_id,reason=body.reason,
        preserve_statement=bool(row["preserve_statement"]),source={"proposal_id":proposal_id,"kind":row["kind"]})
    db.execute("UPDATE problem_change_proposals SET status='applied',applied_revision_id=?,updated_at=? WHERE id=?", (revision["id"],now(),proposal_id))
    db.commit()
    return {"data": {"id": str(problem_id), "revision_detail": revision_metadata(revision), "proposal_id": proposal_id}}


def process_validation():
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM problem_change_proposals WHERE status='validating' AND lease_until<=? AND next_attempt_at<=? ORDER BY created_at LIMIT 1", (time.time(),time.time())).fetchone()
        if row is None:
            return False
        row = dict(row)
        lease = time.time()+600
        db.execute("UPDATE problem_change_proposals SET lease_until=?,attempts=attempts+1 WHERE id=?", (lease,row["id"]))
        revision = dict(db.execute("SELECT * FROM problem_revisions WHERE id=?", (row["expected_revision"],)).fetchone())
        uploaded_files = {item["slot"]:proposal_directory(row["id"])/item["digest"] for item in db.execute("SELECT * FROM problem_proposal_files WHERE proposal_id=?", (row["id"],))}
    directory = proposal_directory(row["id"])
    stage = ExitStack()
    candidate = None
    try:
        work = stage.enter_context(temporary_directory())
        candidate = work/"candidate.zip"
        if row["kind"] == "package":
            shutil.copyfile(directory/row["upload_digest"],candidate)
        else:
            from .package_changes import build_candidate_package
            build_candidate_package(candidate,revision,changes=json.loads(row["changes"]),uploaded_files=uploaded_files)
        with candidate.open("rb") as source:
            digest = hashlib.file_digest(source,"sha256").hexdigest()
        if candidate.stat().st_size > publications.MAX_PACKAGE:
            raise ValueError("ZOJ ZIP은 2 GiB 이하여야 합니다.")
        if row["kind"] == "package" and digest != row["upload_digest"]:
            raise ValueError("전송한 ZIP의 무결성을 확인할 수 없습니다.")
        with candidate.open("rb") as source:
            validated = core_judge.validate_package(source)
            from .catalog_migration import normalize_spec
            validated = normalize_spec(validated)
        before, after = json.loads(revision["document"]), validated["document"]
        from .publication_updates import change_diff
        content_changed = (not row["preserve_statement"] and
                           change_diff(revision, after, validated["judge"], digest, candidate_path=candidate)["content_changed"])
        diff = {"content_changed": bool(content_changed), "judge_changed": json.loads(revision["judge_spec"]) != validated["judge"] or
                any(before.get(key)!=after.get(key) for key in ("time_limit_ms","memory_limit_mb","languages")),
                "testcases_before":len(json.loads(revision["judge_spec"])["testcases"]),
                "testcases_after":len(validated["judge"]["testcases"])}
        destination = publications.archive_path(digest)
        if not destination.exists():
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=work,delete=False) as source:
                    temporary = Path(source.name)
                    with candidate.open("rb") as inbound:
                        shutil.copyfileobj(inbound,source,1024**2)
                try:
                    os.link(temporary,destination)
                except FileExistsError:
                    pass
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        with destination.open("rb") as source:
            if hashlib.file_digest(source,"sha256").hexdigest() != digest:
                raise ValueError("저장한 ZIP의 무결성을 확인할 수 없습니다.")
        with connect() as db:
            db.execute("UPDATE problem_change_proposals SET status='validated',digest=?,validated=?,error=NULL,lease_until=0,updated_at=? WHERE id=? AND lease_until=?",
                       (digest,json.dumps({"package":validated,"diff":diff}),now(),row["id"],lease))
    except (HTTPException,OSError,ValueError,KeyError,zipfile.BadZipFile) as error:
        transient = isinstance(error,HTTPException) and error.status_code==503 and row["attempts"]<2
        message = "자료 검증에 실패했습니다. 파일과 변경 내용을 확인해 주세요."
        if isinstance(error, HTTPException) and 400 <= error.status_code < 500:
            detail = error.detail.get("message") if isinstance(error.detail,dict) else error.detail
            if isinstance(detail,str):
                message = detail[:1000]
        elif isinstance(error,ValueError):
            message = str(error)[:1000] or message
        with connect() as db:
            db.execute("UPDATE problem_change_proposals SET status=?,error=?,next_attempt_at=?,lease_until=0,updated_at=? WHERE id=? AND lease_until=?",
                       ("validating" if transient else "failed", "공용 검증 서버에 연결하지 못했습니다." if transient else message, time.time()+10,now(),row["id"],lease))
    finally:
        try:
            if candidate is not None:
                candidate.unlink(missing_ok=True)
        finally:
            stage.close()
    return True


async def dispatch(stop):
    while not stop.is_set():
        try:
            if await asyncio.to_thread(process_validation):
                continue
        except Exception:
            # A database outage cannot terminate the independent judge worker.
            log.exception("Problem proposal worker could not access its queue")
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass
