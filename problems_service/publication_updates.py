from .temporary_workspaces import directory as temporary_directory
"""Reviewed Editor updates preserve the public problem number and old versions."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Annotated, Any, Literal
from uuid import uuid4
import zipfile
from .package_reader import open_package

from fastapi import APIRouter, Depends, HTTPException, Path as ApiPath, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from . import catalog_algorithms, core_admin, core_judge, publications, revisions, sso
from .auth import ProblemsUser, require_problems_user
from .db import connect, get_db, now
from .operator_badges import change_actor
from .revision_history import compare


EDITOR_PATH = "/editor/problems/publication-updates"
UPDATE_SCOPE = frozenset({"problems.content.update", "problems.judge.update"})
RequestId = Annotated[str, ApiPath(pattern=r"^[a-f0-9]{32}$")]
Db = Annotated[Any, Depends(get_db)]
router = APIRouter()
admin_router = APIRouter(prefix="/internal/core-admin/problem-updates",
                         dependencies=[Depends(core_admin.require_core_admin)])
SCHEMA = """
CREATE TABLE IF NOT EXISTS problem_update_requests (
    id TEXT PRIMARY KEY,
    problem_id INTEGER NOT NULL REFERENCES publications(id),
    base_revision_id INTEGER NOT NULL REFERENCES problem_revisions(id),
    base_revision INTEGER NOT NULL,
    source_problem_id TEXT NOT NULL,
    source_revision INTEGER NOT NULL,
    digest TEXT NOT NULL,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    title TEXT NOT NULL,
    document TEXT NOT NULL,
    judge_spec TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','changes_requested','approved','rejected')),
    created_at TEXT NOT NULL,
    reviewed_at TEXT,
    reviewer_id TEXT,
    review_note TEXT,
    applied_revision_id INTEGER REFERENCES problem_revisions(id),
    UNIQUE(problem_id,base_revision,source_problem_id,source_revision,digest,author_id)
);
CREATE INDEX IF NOT EXISTS problem_updates_status ON problem_update_requests(status,created_at DESC);
CREATE INDEX IF NOT EXISTS problem_updates_author ON problem_update_requests(author_id,created_at DESC);
CREATE INDEX IF NOT EXISTS problem_updates_history ON problem_update_requests(problem_id,created_at DESC);
CREATE TABLE IF NOT EXISTS problem_update_decisions (
    id INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL REFERENCES problem_update_requests(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    actor TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS problem_decisions_request ON problem_update_decisions(request_id,id);
"""


def init_updates(db):
    db.executescript(SCHEMA)


def author_access(author):
    if not sso.enabled():
        if author.get("suspended") is True:
            raise HTTPException(403, "정지된 계정은 수정 요청을 보낼 수 없습니다.")
        return {"permissions": sorted(UPDATE_SCOPE) if author.get("is_service_master") else []}
    access = sso.call("author-access", {"account_id": author["account_id"]})
    if access.get("account_id") != author["account_id"]:
        raise HTTPException(503, "작성자 권한을 확인하지 못했습니다.")
    return access


def can_request(row, author, access, source_id=None, db=None):
    if row["author_id"] == author["account_id"] or UPDATE_SCOPE.intersection(access.get("permissions", [])):
        return True
    # This source ID is bound into the Editor signature. Editor signs only
    # after checking the caller's publish permission on that exact project.
    if source_id and row["source_kind"] == "editor" and row["source_id"] == source_id:
        return True
    return bool(source_id and db and db.execute(
        "SELECT 1 FROM problem_update_requests WHERE problem_id=? AND source_problem_id=? AND status='approved'",
        (row["id"], source_id),
    ).fetchone())


REQUEST_FIELDS = """id,problem_id,title,source_problem_id,source_revision,base_revision,status,
                    created_at,reviewed_at,review_note,author_id,author_name"""


def request_view(row):
    return {
        "id": row["id"], "request_kind": "update", "target_problem_id": str(row["problem_id"]),
        "problem_id": str(row["problem_id"]) if row["status"] == "approved" else None,
        "title": row["title"], "source_problem_id": row["source_problem_id"],
        "source_revision": row["source_revision"], "base_revision": row["base_revision"],
        "status": row["status"], "created_at": row["created_at"],
        "reviewed_at": row["reviewed_at"], "review_note": row["review_note"],
        "author_id": row["author_id"], "author_name": row["author_name"],
    }


def target_rows(db, author, access, source_id, target=None):
    linked = {row[0] for row in db.execute(
        "SELECT DISTINCT problem_id FROM problem_update_requests WHERE source_problem_id=? AND status='approved'", (source_id,),
    )}
    fields = "id,title,revision_number,source_kind,source_id"
    if target is not None:
        rows = [_published_target(db, target, author, access, source_id)]
    elif UPDATE_SCOPE.intersection(access.get("permissions", [])):
        rows = db.execute(f"SELECT {fields} FROM publications WHERE status='approved' ORDER BY id DESC LIMIT 200")
    else:
        rows = db.execute(f"""SELECT {fields} FROM publications WHERE status='approved' AND
                          (author_id=? OR (source_kind='editor' AND source_id=?) OR id IN
                           (SELECT problem_id FROM problem_update_requests WHERE source_problem_id=? AND status='approved'))
                          ORDER BY id DESC LIMIT 200""", (author["account_id"], source_id, source_id))
    # Only public metadata is returned. A directory lookup never grants access
    # to the original package, hidden tests, administrator history or actions.
    return [{"id": str(row["id"]), "title": row["title"], "revision": row["revision_number"],
             "source_kind": row["source_kind"],
             **({"algorithm_ids": catalog_algorithms.editor_algorithm_ids(row)} if target is not None else {}),
             "editor_project_id": source_id if row["id"] in linked else (
                 row["source_id"] if row["source_kind"] == "editor" else None)}
            for row in rows]


@router.get(EDITOR_PATH)
def author_requests(source_problem_id: publications.SourceId, auth=Depends(publications.signed_editor),
                    target_problem_id: Annotated[int | None, Query(ge=1, le=2**63-1)] = None):
    email, digest = auth
    if digest != hashlib.sha256(b"").hexdigest():
        raise HTTPException(401, "서명한 요청 본문과 일치하지 않습니다.")
    try:
        author = publications.publishing_account(email)
    except HTTPException as exc:
        if exc.status_code == 409 and isinstance(exc.detail, dict) and exc.detail.get("code") == "problems_handle_required":
            return {"data": {"requests": [], "targets": []}}
        raise
    access = author_access(author)
    with connect() as db:
        rows = db.execute(
            f"SELECT {REQUEST_FIELDS} FROM problem_update_requests WHERE source_problem_id=? AND author_id=? ORDER BY created_at DESC LIMIT 100",
            (source_problem_id, author["account_id"]),
        ).fetchall()
        return {"data": {"requests": [request_view(row) for row in rows],
                         "targets": target_rows(db, author, access, source_problem_id, target_problem_id)}}


def _published_target(db, target, author, access, source_id):
    row = db.execute("SELECT * FROM publications WHERE id=? AND status='approved'", (target,)).fetchone()
    if row is None:
        raise HTTPException(404, "수정할 공개 문제를 찾을 수 없습니다.")
    if not can_request(row, author, access, source_id, db):
        raise HTTPException(403, "이 문제의 수정 요청을 보낼 권한이 없습니다.")
    return row


def prepare_update(path, digest, source_id, source_revision, author, target, expected_revision):
    access = author_access(author)
    with connect() as db:
        problem = _published_target(db, target, author, access, source_id)
        previous = db.execute(
            """SELECT * FROM problem_update_requests
               WHERE problem_id=? AND base_revision=? AND source_problem_id=? AND source_revision=? AND digest=? AND author_id=?""",
            (target, expected_revision, source_id, source_revision, digest, author["account_id"]),
        ).fetchone()
        if previous:
            return request_view(previous)
        current = revisions.ensure_current_revision(db, target)
        if current["number"] != expected_revision:
            raise HTTPException(409, "공개 문제가 변경되었습니다. 현재 버전을 다시 확인해 주세요.")
    with path.open("rb") as package:
        validated = core_judge.validate_package(package)
        from .catalog_migration import normalize_spec
        validated = normalize_spec(validated)
    catalog_algorithms.attach_editor_tags(path, validated["document"])
    previous_tags = json.loads(current["document"]).get("algorithm_ids")
    if isinstance(previous_tags, list):
        validated["document"].setdefault("algorithm_ids", previous_tags)
    elif validated["document"].get("algorithm_ids") == catalog_algorithms.editor_algorithm_ids(problem):
        # Round-tripping the legacy classification isn't an author edit.
        validated["document"].pop("algorithm_ids", None)
    # Uploading and validation can take minutes. Do not retain an operator's
    # old grants or suspension state from before the upload.
    access = author_access(author)
    destination = publications.archive_path(digest)
    try:
        os.link(path, destination)
    except FileExistsError:
        with destination.open("rb") as existing:
            if hashlib.file_digest(existing, "sha256").hexdigest() != digest:
                raise HTTPException(409, "저장된 패키지의 무결성을 확인해 주세요.")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _published_target(db, target, author, access, source_id)
        previous = db.execute(
            """SELECT * FROM problem_update_requests
               WHERE problem_id=? AND base_revision=? AND source_problem_id=? AND source_revision=? AND digest=? AND author_id=?""",
            (target, expected_revision, source_id, source_revision, digest, author["account_id"]),
        ).fetchone()
        if previous:
            return request_view(previous)
        current = revisions.ensure_current_revision(db, target)
        if current["number"] != expected_revision:
            raise HTTPException(409, "검증 중 공개 문제가 변경되었습니다. 새 버전을 확인해 주세요.")
        identifier = uuid4().hex
        db.execute(
            """INSERT INTO problem_update_requests
               (id,problem_id,base_revision_id,base_revision,source_problem_id,source_revision,digest,
                author_id,author_name,title,document,judge_spec,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (identifier, target, current["id"], current["number"], source_id, source_revision, digest,
             author["account_id"], author["handle"], validated["document"]["title"],
             revisions.canonical(validated["document"]), revisions.canonical(validated["judge"]), now()),
        )
        return request_view(db.execute("SELECT * FROM problem_update_requests WHERE id=?", (identifier,)).fetchone())


def maybe_update_request(path, digest, source_id, source_revision, author):
    """Old Editor clients must not create another public number for an update."""
    with connect() as db:
        exact = db.execute(
            """SELECT * FROM publications WHERE source_kind='editor' AND source_id=? AND
               source_revision=? AND digest=? AND author_id=? AND status='approved'""",
            (source_id, source_revision, digest, author["account_id"]),
        ).fetchone()
        if exact:
            return publications.publish_response(exact)
        candidates = db.execute(
            """SELECT id,revision_number FROM publications WHERE status='approved' AND
               ((source_kind='editor' AND source_id=?) OR id IN
                 (SELECT problem_id FROM problem_update_requests WHERE source_problem_id=? AND status='approved'))""",
            (source_id, source_id),
        ).fetchall()
    if not candidates:
        return None
    if len(candidates) != 1:
        raise HTTPException(409, "연결된 공개 문제가 여러 개입니다. 수정 대상을 직접 선택해 주세요.")
    return prepare_update(path, digest, source_id, source_revision, author,
                          candidates[0]["id"], candidates[0]["revision_number"])


@router.post(EDITOR_PATH, status_code=202)
async def submit_update(
    request: Request, source_problem_id: publications.SourceId,
    source_revision: Annotated[int, Query(ge=0, le=2**31 - 1)],
    target_problem_id: Annotated[int, Query(ge=1, le=2**63 - 1)],
    expected_revision: Annotated[int, Query(ge=1, le=2**31 - 1)],
    auth=Depends(publications.signed_editor),
):
    email, expected_digest = auth
    if request.headers.get("content-type", "").split(";")[0] != "application/zip":
        raise HTTPException(415, "에디터에서 검증한 ZOJ ZIP을 전송해 주세요.")
    if not publications.UPLOADS.acquire(blocking=False):
        raise HTTPException(429, "다른 공개 요청을 처리 중입니다. 잠시 후 다시 시도하세요.")
    try:
        author = await run_in_threadpool(publications.publishing_account, email)
        with temporary_directory() as directory:
            path = Path(directory) / "update.zip"
            digest = hashlib.sha256()
            size = 0
            with path.open("wb") as target:
                path.chmod(0o600)
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > publications.MAX_PACKAGE:
                        raise HTTPException(413, "ZOJ ZIP은 2 GiB까지 전송할 수 있습니다.")
                    digest.update(chunk)
                    await run_in_threadpool(target.write, chunk)
            if digest.hexdigest() != expected_digest:
                raise HTTPException(401, "ZIP 파일이 서명한 내용과 일치하지 않습니다.")
            result = await run_in_threadpool(prepare_update, path, expected_digest, source_problem_id,
                                             source_revision, author, target_problem_id, expected_revision)
        return {"data": result}
    finally:
        publications.UPLOADS.release()


@router.get("/me/management-access")
def management_access(viewer: Annotated[ProblemsUser, Depends(require_problems_user)], response: Response):
    access = author_access({"account_id": viewer.account_id, "is_service_master": viewer.is_service_master})
    response.headers["Cache-Control"] = "private, no-store"
    return {"permissions": access.get("permissions", [])}


@router.get("/me/publication-updates")
def my_updates(db: Db, viewer: Annotated[ProblemsUser, Depends(require_problems_user)]):
    rows = db.execute(f"SELECT {REQUEST_FIELDS} FROM problem_update_requests WHERE author_id=? ORDER BY created_at DESC LIMIT 100",
                      (viewer.account_id,)).fetchall()
    return {"items": [request_view(row) for row in rows]}


def review_reader(request: Request):
    from .admin_access import require
    return require("problems.review.view")(request)


def review_decider(request: Request):
    from .admin_access import require
    return require("problems.review.decide")(request)


def _find(db, identifier):
    row = db.execute("SELECT * FROM problem_update_requests WHERE id=?", (identifier,)).fetchone()
    if row is None:
        raise HTTPException(404, "수정 요청을 찾을 수 없습니다.")
    return row


def change_diff(current, document, judge, candidate_digest=None, *, candidate_path=None):
    old_document, old_judge = json.loads(current["document"]), json.loads(current["judge_spec"])
    content_keys = ("title", "statement", "default_language", "translations", "assets")
    content_changed = any(old_document.get(key) != document.get(key) for key in content_keys)
    # A changed image payload also changes content, even if its asset name is stable.
    def image_hashes(doc, package_digest, path=None):
        if not doc.get("assets"):
            return {}
        with open_package(path if path is not None else publications.archive_path(package_digest)) as package:
            manifest = json.loads(package.read("manifest.json"))
        files = {item["path"]: item for item in manifest["files"]}
        return {key: (media["mime_type"], files[media["path"]]["sha256"], files[media["path"]]["size"])
                for key, media in doc["assets"].items()}
    if candidate_digest and image_hashes(old_document, current["asset_digest"]) != image_hashes(document, candidate_digest, candidate_path):
        content_changed = True
    def semantic(spec, doc):
        return {
            "testcases": [{k: v for k, v in case.items() if k not in {"input", "output"}} for case in spec.get("testcases", [])],
            "resources": [{k: v for k, v in item.items() if k != "path"} for item in spec.get("resources", [])],
            "limits": {key: doc.get(key) for key in ("time_limit_ms", "memory_limit_mb", "languages")},
            "judge_settings": {key: value for key, value in spec.items() if key not in {"testcases", "resources"}},
        }
    judge_changed = semantic(old_judge, old_document) != semantic(judge, document)
    sections = (["지문"] if content_changed else []) + (["테스트·채점 설정"] if judge_changed else [])
    if old_document.get("algorithm_ids") != document.get("algorithm_ids"):
        sections.append("알고리즘 분류")
        content_changed = True
    return {"content_changed": content_changed, "judge_changed": judge_changed, "sections": sections}


def detail(db, row, *, permissions=None):
    problem = db.execute("SELECT * FROM publications WHERE id=?", (row["problem_id"],)).fetchone()
    current = db.execute("SELECT * FROM problem_revisions WHERE id=? AND problem_id=?",
                         (problem["current_revision_id"], problem["id"])).fetchone()
    if current is None:
        current = revisions.ensure_current_revision(db, row["problem_id"])
    document, judge = json.loads(row["document"]), json.loads(row["judge_spec"])
    base = current if current["id"] == row["base_revision_id"] else db.execute(
        "SELECT * FROM problem_revisions WHERE problem_id=? AND id=?",
        (row["problem_id"], row["base_revision_id"])).fetchone()
    diff = change_diff(base, document, judge, row["digest"])
    required = (["problems.content.update"] if diff["content_changed"] else []) + (
        ["problems.judge.update"] if diff["judge_changed"] else [])
    media = document.get("assets", {})
    def rewrite(text):
        return publications.ASSET.sub(lambda match: f"/api/admin/problems/revision-requests/{row['id']}/assets/{match[1]}"
                                      if match[1] in media else match[0], text)
    preview = {
        "algorithms": catalog_algorithms.for_problem(problem, document),
        "id": str(problem["id"]), "title": document["title"],
        **publications.parse_statement(document.get("statement", ""), rewrite),
        "time_limit_ms": document["time_limit_ms"], "memory_limit_mb": document["memory_limit_mb"],
        "default_language": document.get("default_language", "ko"),
        "statement_translations": {
            code: {"title": item.get("title", ""), **publications.parse_statement(item.get("statement", ""), rewrite)}
            for code, item in document.get("translations", {}).items()
        },
    }
    history = {}
    if permissions is not None:
        decisions = db.execute("""SELECT status,actor,note,created_at FROM problem_update_decisions
                                  WHERE request_id=? ORDER BY id""", (row["id"],)).fetchall()
        history["decisions"] = [{**dict(event), "actor": change_actor(event["actor"])} for event in decisions]
        if not decisions and row["reviewed_at"]:
            history["decisions"].append({"actor": change_actor(row["reviewer_id"]), "status": row["status"],
                                         "note": row["review_note"], "created_at": row["reviewed_at"]})
        history["changes"] = compare(base, row, permissions, review=True)
        if row["applied_revision_id"]:
            history["applied_revision"] = db.execute(
                "SELECT number FROM problem_revisions WHERE problem_id=? AND id=?",
                (row["problem_id"], row["applied_revision_id"])).fetchone()[0]
    return {**request_view(row), **history, "current_revision": current["number"], "problem": preview,
            "document": {key: document.get(key) for key in ("title", "statement", "default_language", "translations")},
            "diff": diff, "required_permissions": required,
            "source_origin": {"kind": "editor", "editor_project_id": row["source_problem_id"]}}


@admin_router.get("")
def review_list(
    db: Db, actor=Depends(review_reader), status: Literal["pending", "changes_requested", "approved", "rejected", "all"] = "pending",
    problem_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    target_problem_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20, offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    if problem_id and target_problem_id and target_problem_id != problem_id:
        raise HTTPException(422, "문제 번호가 일치하지 않습니다.")
    problem_id = problem_id or target_problem_id
    condition, values = ("1=1", []) if status == "all" else ("status=?", [status])
    if problem_id is not None:
        condition += " AND problem_id=?"
        values.append(problem_id)
    rows = db.execute(f"SELECT {REQUEST_FIELDS} FROM problem_update_requests WHERE " + condition + " ORDER BY created_at DESC LIMIT ? OFFSET ?",
                      (*values, limit, offset)).fetchall()
    return {"data": {"items": [request_view(row) for row in rows],
                     "total": db.execute("SELECT count(*) FROM problem_update_requests WHERE " + condition, values).fetchone()[0]}}


@admin_router.get("/lookup")
def review_lookup(db: Db, actor=Depends(review_decider), q: str = "", limit: Annotated[int, Query(ge=1, le=30)] = 20):
    rows = db.execute(
        """SELECT id,problem_id,title,status,base_revision FROM problem_update_requests
           WHERE id LIKE ? OR title LIKE ? ORDER BY created_at DESC LIMIT ?""",
        ("%" + q[:120] + "%", "%" + q[:120] + "%", limit),
    )
    items = []
    for row in rows:
        metadata = detail(db, _find(db, row["id"]))
        items.append({key: metadata[key] for key in (
            "id", "title", "target_problem_id", "status", "base_revision", "current_revision", "required_permissions")})
    return {"data": {"items": items}}


@admin_router.get("/{request_id}")
def review_detail(request_id: RequestId, db: Db, actor=Depends(review_reader)):
    return {"data": detail(db, _find(db, request_id), permissions=actor.permissions)}


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject", "request_changes"]
    note: str = Field(default="", max_length=2000)
    expected_revision: int = Field(ge=1, le=2**31 - 1, strict=True)


def decide(db, identifier, body, actor):
    db.execute("BEGIN IMMEDIATE")
    row = _find(db, identifier)
    if row["status"] not in {"pending", "changes_requested"}:
        raise HTTPException(409, "이미 심사를 마친 수정 요청입니다.")
    if body.decision != "approve" and not body.note.strip():
        raise HTTPException(422, "반려 또는 수정 요청 사유를 입력해 주세요.")
    if body.decision == "approve":
        current = revisions.ensure_current_revision(db, row["problem_id"])
        if current["number"] != row["base_revision"] or body.expected_revision != current["number"]:
            raise HTTPException(409, "요청의 기준 버전과 현재 공개 버전이 다릅니다.")
        view = detail(db, row)
        if not set(view["required_permissions"]) <= actor.permissions:
            raise HTTPException(403, "반영할 지문·채점 자료 수정 권한이 없습니다.")
        applied = revisions.replace_validated_package(
            db, row["problem_id"], expected_revision=current["number"],
            validated={"document": json.loads(row["document"]), "judge": json.loads(row["judge_spec"])},
            digest=row["digest"], actor=actor.account_id, reason=body.note.strip() or "에디터 수정본 승인",
            source={"kind": "editor", "project_id": row["source_problem_id"], "revision": row["source_revision"]},
        )
        status, applied_id = "approved", applied["id"]
    else:
        status, applied_id = ("rejected" if body.decision == "reject" else "changes_requested"), None
    reviewed_at = now()
    # Retain the last decision of a legacy request before changing its status.
    if row["reviewed_at"] and row["reviewer_id"]:
        db.execute("""INSERT INTO problem_update_decisions(request_id,status,actor,note,created_at)
                      SELECT ?,?,?,?,? WHERE NOT EXISTS
                      (SELECT 1 FROM problem_update_decisions WHERE request_id=?)""",
                   (identifier, row["status"], row["reviewer_id"], row["review_note"] or "", row["reviewed_at"], identifier))
    db.execute("""INSERT INTO problem_update_decisions(request_id,status,actor,note,created_at)
                  VALUES(?,?,?,?,?)""", (identifier, status, actor.account_id, body.note.strip(), reviewed_at))
    db.execute(
        """UPDATE problem_update_requests SET status=?,reviewed_at=?,reviewer_id=?,review_note=?,applied_revision_id=?
           WHERE id=?""", (status, reviewed_at, actor.account_id, body.note.strip(), applied_id, identifier),
    )
    return request_view(_find(db, identifier))


@admin_router.post("/{request_id}/decision")
def review_decision(request_id: RequestId, body: Decision, db: Db, actor=Depends(review_decider)):
    return {"data": decide(db, request_id, body, actor)}


@admin_router.get("/{request_id}/assets/{asset_id}")
def review_asset(request_id: RequestId, asset_id: str, db: Db, actor=Depends(review_reader)):
    row = _find(db, request_id)
    media = json.loads(row["document"]).get("assets", {}).get(asset_id)
    if not media:
        raise HTTPException(404, "지문 이미지를 찾을 수 없습니다.")
    with open_package(publications.archive_path(row["digest"])) as package:
        info = package.getinfo(media["path"])
        if info.file_size > 10 * 1024**2:
            raise HTTPException(413, "미리보기 이미지가 너무 큽니다.")
        value = package.read(info)
    return Response(value, media_type=media["mime_type"],
                    headers={"Cache-Control": "private, no-store", "Content-Security-Policy": "sandbox"})
