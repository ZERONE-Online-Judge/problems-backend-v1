"""Inspect one Core operation against its pinned problem revision."""

import hashlib
import json
import time
import zipfile
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import core_judge, publications, rejudging, revisions
from .db import now
from .package_reader import open_package
from .submission_catalog import current

router = APIRouter()
PREVIEW = 64 * 1024


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    operation: str = Field(pattern=r"^[a-f0-9]{32}$")
    source_sha: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    case_index: int | None = Field(default=None, ge=1)


class Retry(Target):
    actor_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=500)


def resolve(db, body):
    batch = db.execute(
        """
        SELECT s.id, s.problem_revision_id, b.case_orders, 0 AS archived
        FROM submission_batch_runs b JOIN submissions s ON s.id=b.submission_id WHERE b.operation_id=?
        UNION ALL
        SELECT a.submission_id, a.problem_revision_id, b.case_orders, 1
        FROM submission_attempt_batches b JOIN submission_attempts a ON a.id=b.attempt_id WHERE b.operation_id=?
        """,
        (body.operation, body.operation),
    ).fetchone()
    if not batch:
        raise HTTPException(404, "이 채점 기록에 연결된 제출을 찾을 수 없습니다.")
    sub = db.execute("SELECT * FROM submissions WHERE id=?", (batch["id"],)).fetchone()
    if body.source_sha and hashlib.sha256(sub["source_code"].encode()).hexdigest() != body.source_sha:
        raise HTTPException(409, "제출 코드가 채점 당시와 다릅니다.")
    return sub, batch


def disabled(db, sub, batch):
    if batch["archived"]:
        return "이전 채점 기록입니다. 최근 기록에서 재채점해 주세요."
    if not current(sub) or sub["problem_revision_id"] is None:
        return "이전 채점 환경의 제출은 재채점할 수 없습니다."
    if (
        sub["status"] not in rejudging.FINAL
        or sub["lease_until"] > time.time()
        or db.execute(
            "SELECT 1 FROM rejudge_items WHERE submission_id=? AND status IN ('waiting','running')",
            (sub["id"],),
        ).fetchone()
    ):
        return "이미 채점 또는 재채점 중입니다."
    if not db.execute(
        "SELECT 1 FROM publications WHERE id=? AND status='approved'", (sub["problem_id"],)
    ).fetchone():
        return "현재 공개된 문제만 재채점할 수 있습니다."
    if not core_judge.enabled():
        return "공용 채점 연결을 확인해 주세요."
    return None


def preview(package, path):
    size = package.getinfo(path).file_size
    with package.open(path) as stream:
        raw = stream.read(PREVIEW)
    return {"text": raw.decode("utf-8", "replace"), "bytes": size, "truncated": size > len(raw)}


@router.post("/judge-inspection")
def inspect(body: Target, db: publications.Db):
    db.execute("BEGIN")
    sub, batch = resolve(db, body)
    revision = db.execute(
        "SELECT * FROM problem_revisions WHERE id=? AND problem_id=?",
        (batch["problem_revision_id"], sub["problem_id"]),
    ).fetchone()
    orders = json.loads(batch["case_orders"])
    index = body.case_index
    if index is not None and index not in orders:
        raise HTTPException(404, "이 작업에 포함되지 않은 테스트입니다.")
    data = {
        "submission_id": sub["id"],
        "language": sub["language"],
        "source_code": sub["source_code"],
        "selected": index,
        "reason_disabled": disabled(db, sub, batch),
    }
    if revision and index is not None:
        data["version"] = revision["number"]
        spec = json.loads(revision["judge_spec"])
        case = next((c for c in spec["testcases"] if c["index"] == index), None)
        data["interactive"] = any(r.get("role") == "interactor" for r in spec.get("resources", []))
        if case:
            try:
                with open_package(publications.archive_path(revision["digest"])) as package:
                    for key, path in (("input", case["input"]), ("expected", case["output"])):
                        data[key] = preview(package, path)
            except (KeyError, OSError, zipfile.BadZipFile):
                data["notice"] = "채점 당시의 테스트 파일을 읽을 수 없습니다."
    return {"data": data}


@router.post("/judge-rejudge", status_code=202)
def retry(body: Retry, db: publications.Db):
    # Recheck operation ownership under the same write lock as the queue insert.
    db.execute("BEGIN IMMEDIATE")
    sub, batch = resolve(db, body)
    blocked = disabled(db, sub, batch)
    if blocked:
        raise HTTPException(409, blocked)
    target = revisions.ensure_current_revision(db, sub["problem_id"])
    identifier, timestamp = uuid4().hex, now()
    db.execute(
        "INSERT INTO rejudge_requests VALUES(?,?,?,?,?,?,?,?)",
        (
            identifier,
            sub["problem_id"],
            target["id"],
            body.actor_id,
            body.reason,
            "queued",
            timestamp,
            timestamp,
        ),
    )
    db.execute("INSERT INTO submission_rejudges VALUES(?,?)", (identifier, body.operation))
    db.execute(
        """INSERT INTO rejudge_items(request_id,submission_id,execution_id,target_revision_id,status)
                  VALUES(?,?,?,?,'waiting')""",
        (identifier, sub["id"], uuid4().hex, target["id"]),
    )
    db.commit()
    return {"data": {"id": identifier, "status": "queued", "submission_id": sub["id"]}}
