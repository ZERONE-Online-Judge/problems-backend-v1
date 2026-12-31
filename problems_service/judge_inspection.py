"""Inspect one Core operation against its pinned problem revision."""

import hashlib
import json
import zipfile

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import publications, rejudging
from .package_reader import open_package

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
    return rejudging.single_blocked(db, sub)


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
    if batch["archived"]:
        raise HTTPException(409, disabled(db, sub, batch))
    result = rejudging.enqueue_single(db, sub, operation=body.operation, actor=body.actor_id, reason=body.reason)
    db.commit()
    return {"data": result}
