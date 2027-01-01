from .user_rating import account_badges, tiered, with_tier
from . import protection, sample_runs, solved_ac
from .runtime_errors import public_runtime_reason
from .judge_catalog import effective_limits
from .operator_badges import PUBLIC_AUTHOR_SQL, SERVICE_HANDLE, badge
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST, ACTIVE_LANGUAGES, PROFILES
from .submission_catalog import metadata as language_metadata, current as current_catalog, require_current as require_current_catalog
import asyncio
import json
import logging
import re
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from math import ceil
from sqlite3 import Connection
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import difficulty, core_judge, judge_batches, judge_status, rejudge_history, rejudging, revisions, submission_sharing, upstream
from .auth import ProblemsUser, optional_problems_user, require_problems_user
from .db import connect, get_db, now
from .publications import SOURCE_NAMES, ProblemId, can_judge, difficulty_fields, find_problem, programming_languages


router = APIRouter()
log = logging.getLogger(__name__)
Db = Annotated[Connection, Depends(get_db)]
Member = Annotated[ProblemsUser, Depends(require_problems_user)]
ACTIVE = ("waiting", "preparing", "judging")
FINAL = {
    "accepted", "wrong_answer", "compile_error", "runtime_error", "time_limit_exceeded",
    "memory_limit_exceeded", "output_limit_exceeded", "system_error",
}
ACTIVE_SQL = "('waiting','preparing','judging')"
CODE_LIMIT = 1024 * 1024
CORE_OPERATION = """COALESCE((SELECT operation_id FROM submission_batch_runs
                      WHERE submission_id=submissions.id AND status IN ('waiting','preparing','judging')
                      ORDER BY batch_index LIMIT 1),
                     CASE WHEN submissions.run_id=submissions.id OR submissions.run_id=submissions.execution_id
                          THEN submissions.run_id END)"""
SELECT = """SELECT submissions.*,COALESCE(revision.title,publications.title) AS problem_title,
                   revision.number AS problem_revision,
                   revision.judge_spec AS pinned_judge_spec,
                   length(CAST(submissions.source_code AS BLOB)) AS source_length_bytes,
                   """ + submission_sharing.SHARING_COLUMNS + "," + CORE_OPERATION + " AS core_operation_id" + """
            FROM submissions JOIN publications ON publications.id=submissions.problem_id
            LEFT JOIN problem_revisions AS revision ON revision.id=submissions.problem_revision_id AND revision.problem_id=submissions.problem_id
            """ + submission_sharing.SHARING_JOIN
SUBMISSION_FIELDS = (
    "id", "problem_id", "language", "language_catalog", "language_catalog_digest", "status", "created_at", "updated_at", "execution_started_at",
    "runtime_ms", "memory_kb", "score", "submission_number",
)
PUBLIC_FIELDS = (*SUBMISSION_FIELDS, "author_handle")
OWNER_FIELDS = (*SUBMISSION_FIELDS, "problem_title", "problem_revision")
PUBLIC_JOIN = (" FROM submissions JOIN publications ON publications.id=submissions.problem_id"
               + submission_sharing.SHARING_JOIN)
HANDLE = re.compile(r"[a-z0-9_.]{3,24}")
LANGUAGE_FAMILIES = {}
for _language in SOURCE_NAMES:
    _family = PROFILES[_language]["monacoLanguage"] if _language in PROFILES else {"python3": "python"}.get(_language)
    if _family:
        LANGUAGE_FAMILIES.setdefault(_family, []).append(_language)


class SharingSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code_public: bool
    code_public_only_when_accepted: bool


class Source(BaseModel):
    language: str = Field(min_length=1, max_length=30)
    source_code: str = Field(min_length=1, max_length=CODE_LIMIT)
    code_public: bool = Field(default=False, strict=True)
    code_public_only_when_accepted: bool = Field(default=False, strict=True)


def public_handle(value):
    return value if value and HANDLE.fullmatch(value) else None


def view(row, *, detail=False, viewer=None, solved=False):
    # Public and owner responses are intentional projections. Future internal
    # worker columns must not disclose testcase counts or execution receipts.
    public = {key: row[key] for key in OWNER_FIELDS if key in row.keys()}
    if detail:
        public["source_code"] = row["source_code"]
        public["message"] = row["message"] if row["status"] == "compile_error" else None
    public.update(language_metadata(row))
    public.update(submission_sharing.source_access(row, viewer, solved=solved))
    public["source_length_bytes"] = row["source_length_bytes"]
    public["estimated_start_seconds"] = None
    public["estimate_reason"] = None
    if "author_handle" in row.keys():
        public["author_handle"] = public_handle(row["author_handle"])
        public.update(badge(row["account_id"], public["author_handle"]))
    public["problem_id"] = str(public["problem_id"])
    if public["status"] in ACTIVE:
        for key in ("runtime_ms", "memory_kb", "score"):
            public[key] = None
    if public["status"] == "runtime_error":
        public["runtime_reason"] = public_runtime_reason(row["message"])
    if public["score"] is not None:
        public["max_score"] = submission_sharing.submission_maximum(row)
    return public


def filter_conditions(*, handle=None, language=None, language_family=None, status=None):
    if language is not None and language not in SOURCE_NAMES:
        raise HTTPException(422, detail="지원하는 제출 언어를 선택해 주세요.")
    if language_family is not None and language_family not in LANGUAGE_FAMILIES:
        raise HTTPException(422, detail="지원하는 언어 묶음을 선택해 주세요.")
    if status is not None and status not in FINAL - {"system_error"} and status not in ACTIVE:
        raise HTTPException(422, detail="지원하는 제출 상태를 선택해 주세요.")
    conditions, values = [], []
    for field, value in (("author_handle", handle.lower() if handle else None), ("language", language), ("status", status)):
        if value is not None:
            conditions.append(f"submissions.{field}=?")
            values.append(value)
    if language_family is not None:
        languages = LANGUAGE_FAMILIES[language_family]
        conditions.append("submissions.language IN (" + ",".join("?" for _ in languages) + ")")
        values.extend(languages)
    return conditions, values


def estimate_rows(db, rows, items, queue):
    """Attach advisory start estimates without exposing queue IDs or test data."""
    if not any(row["status"] == "waiting" for row in rows):
        for row, item in zip(rows, items):
            if row["status"] in ("preparing", "judging"):
                item["estimate_reason"] = "started"
        return
    # Jobs not dispatched to Core yet follow its queue plus their own stable
    # local FIFO. Historical language environments cannot be dispatched.
    pending = db.execute(f"""SELECT submissions.id,submissions.next_attempt_at FROM submissions
        WHERE submissions.status='waiting' AND submissions.language_catalog=?
          AND submissions.language_catalog_digest=? AND submissions.run_id IS NULL AND ({CORE_OPERATION}) IS NULL
          AND (NOT EXISTS(SELECT 1 FROM submission_batch_runs WHERE submission_id=submissions.id)
               OR (EXISTS(SELECT 1 FROM submission_batch_runs WHERE submission_id=submissions.id
                          AND status='pending' AND attempted=0)
                   AND NOT EXISTS(SELECT 1 FROM submission_batch_runs WHERE submission_id=submissions.id
                         AND (status IN ('waiting','preparing','judging') OR (status='pending' AND attempted=1)))))
        ORDER BY submissions.next_attempt_at,submissions.created_at,submissions.id""", (CATALOG_ID,CATALOG_DIGEST)).fetchall()
    local_positions = {row["id"]: index for index, row in enumerate(pending)}
    dispatch_after = {row["id"]: max(0,row["next_attempt_at"]-time.time()) for row in pending}
    for row, item in zip(rows, items):
        if row["status"] in ("preparing", "judging"):
            item["estimate_reason"] = "started"
        elif row["status"] == "waiting":
            operation = row["core_operation_id"]
            position = queue.waiting_positions.get(operation) if queue and operation else None
            if position is None and not operation and row["id"] in local_positions and queue:
                position = queue.waiting_count + local_positions[row["id"]]
            if position is not None:
                value, reason = judge_status.estimate(queue,position)
                if value is not None and dispatch_after.get(row["id"],0)>value:
                    value,reason = ceil(dispatch_after[row["id"]]),"estimated"
            else:
                _, capacity_reason = judge_status.estimate(queue,0)
                value = None
                reason = capacity_reason if capacity_reason in {"offline","paused"} else "insufficient_data"
            item.update(estimated_start_seconds=value, estimate_reason=reason)


def _validate_source(body: Source):
    try:
        source_length = len(body.source_code.encode("utf-8"))
    except UnicodeError:
        raise HTTPException(422, detail="올바른 UTF-8 소스 코드를 입력해 주세요.") from None
    if not body.source_code.strip() or source_length > CODE_LIMIT:
        raise HTTPException(422, detail="1 MiB 이하의 소스 코드를 입력해 주세요.")


class SampleRequest(Source):
    statement_language: str | None = Field(default=None, max_length=100)


def _sample_ticket(viewer, problem_id, token=None):
    secret = core_judge.settings.core_judge_token
    if not secret or not core_judge.enabled():
        raise HTTPException(503, "예제 실행을 사용할 수 없습니다.")
    try:
        return sample_runs.ticket(secret.get_secret_value(), ["problems", problem_id, viewer.account_id], token)
    except ValueError:
        raise HTTPException(404, "예제 실행 기록을 찾을 수 없습니다.") from None


@router.post("/problems/{problem_id}/sample-runs", status_code=202)
def start_sample_run(problem_id: ProblemId, body: SampleRequest, db: Db, viewer: Member, request: Request):
    protection.check(request, viewer, "sample")
    _validate_source(body)
    problem = find_problem(db, problem_id)
    document = json.loads(problem["document"])
    spec = json.loads(problem["judge_spec"])
    languages = programming_languages(document)
    if not can_judge(problem, spec, languages):
        raise HTTPException(503, "현재 이 문제의 채점을 사용할 수 없습니다.")
    if body.language not in ACTIVE_LANGUAGES or body.language not in languages:
        raise HTTPException(422, "이 문제에서 사용할 수 있는 언어를 선택해 주세요.")
    translations = document.get("translations") or {}
    alternate = translations.get(body.statement_language) if isinstance(translations, dict) else None
    pairs = sample_runs.examples(alternate.get("statement") if isinstance(alternate, dict) else "",
                                 document.get("statement"))
    if not pairs:
        raise HTTPException(422, "실행할 수 있는 입출력 예제가 없습니다.")
    signed, job_id = _sample_ticket(viewer, problem_id)
    if sample_runs.throttle(viewer.account_id):
        raise HTTPException(429, "잠시 후 다시 실행해 주세요.")
    overrides = spec["language_resource_limits"].get(body.language, {})
    limits = effective_limits(document["time_limit_ms"], document["memory_limit_mb"], body.language, overrides)
    target = {
        "problem_id": str(problem_id), "title": problem["title"],
        "time_limit_ms": document["time_limit_ms"], "memory_limit_mb": document["memory_limit_mb"],
        "language_resource_limits": {body.language: limits},
    }
    core_judge.request("/jobs", "POST", payload=sample_runs.job(job_id, body.language, body.source_code, target, pairs),
                       actor_account_id=viewer.account_id, problem_label=(problem_id, problem["title"]))
    return {"token": signed, "examples": pairs}


@router.get("/problems/{problem_id}/sample-runs/{token}")
def read_sample_run(problem_id: ProblemId, token: str, db: Db, viewer: Member, response: Response):
    _, job_id = _sample_ticket(viewer, problem_id, token)
    if db.execute("SELECT 1 FROM publications WHERE id=? AND status='approved'", (problem_id,)).fetchone() is None:
        raise HTTPException(404, "문제를 찾을 수 없습니다.")
    path = "/jobs/" + job_id
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return sample_runs.progress(job_id, core_judge.request(path), lambda: core_judge.request(path + "/result"))
    except LookupError:
        raise HTTPException(404, "예제 실행 기록을 찾을 수 없습니다.") from None


@router.post("/problems/{problem_id}/submissions", status_code=202)
def submit_request(problem_id: ProblemId, body: Source, db: Db, viewer: Member, request: Request):
    protection.check(request, viewer, "submission")
    return submit(problem_id, body, db, viewer)


def submit(problem_id: ProblemId, body: Source, db: Db, viewer: Member):
    _validate_source(body)
    db.execute("BEGIN IMMEDIATE")
    problem = find_problem(db, problem_id)
    revision = revisions.ensure_current_revision(db, problem_id)
    document = json.loads(revision["document"])
    languages = programming_languages(document)
    spec = json.loads(revision["judge_spec"])
    if not can_judge(problem, spec, languages):
        raise HTTPException(
            503, detail={"code": "problems_judging_unavailable", "message": "현재 이 문제의 채점을 접수할 수 없습니다."},
        )
    if body.language not in ACTIVE_LANGUAGES or body.language not in languages:
        raise HTTPException(422, detail="이 문제에서 사용할 수 있는 언어를 선택해 주세요.")
    submission_id = uuid4().hex
    created = now()
    pending = db.execute(
        f"SELECT count(*) FROM submissions WHERE account_id=? AND status IN {ACTIVE_SQL}", (viewer.account_id,),
    ).fetchone()[0]
    global_pending = db.execute(f"SELECT count(*) FROM submissions WHERE status IN {ACTIVE_SQL}").fetchone()[0]
    if pending >= 8 or global_pending >= 256:
        raise HTTPException(429, detail="채점 대기열이 가득 찼습니다. 완료 후 다시 제출해 주세요.")
    db.execute(
        """INSERT INTO submissions(id,problem_id,account_id,author_handle,language,source_code,created_at,updated_at,progress_total,problem_revision_id,language_catalog,language_catalog_digest)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (submission_id, problem_id, viewer.account_id, public_handle(viewer.handle),
         body.language, body.source_code, created, created, len(spec["testcases"]), revision["id"], CATALOG_ID, CATALOG_DIGEST),
    )
    _save_sharing(db, submission_id, viewer.account_id, body)
    db.commit()
    result = db.execute(SELECT + " WHERE submissions.id=?", (submission_id,)).fetchone()
    return view(result, detail=True, viewer=viewer)


def _save_sharing(db: Connection, submission_id: str, account_id: str, body: SharingSettings | Source):
    # Keep the legacy public flag off for conditional shares, including after a rollback.
    accepted_only = body.code_public_only_when_accepted
    public = body.code_public and not accepted_only
    updated = db.execute(
        """UPDATE submission_sharing SET code_public=?, code_public_only_when_accepted=?
           WHERE submission_id=? AND EXISTS (
               SELECT 1 FROM submissions AS s WHERE s.id=submission_sharing.submission_id
               AND s.problem_id=submission_sharing.problem_id AND s.account_id=?
           )""",
        (int(public), int(accepted_only), submission_id, account_id),
    )
    if not updated.rowcount:
        raise HTTPException(404, detail="제출 내역을 찾을 수 없습니다.")
    return {"code_public": public or accepted_only, "code_public_only_when_accepted": accepted_only}


@router.put("/submissions/{submission_id}/sharing")
def update_sharing(submission_id: str, body: SharingSettings, db: Db, viewer: Member):
    result = _save_sharing(db, submission_id, viewer.account_id, body)
    db.commit()
    return result


class RejudgeProblem(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    expected_revision: int = Field(ge=1)
    expected_selection: str = Field(pattern=r"^[0-9a-f]{64}$")
    language: str | None = Field(default=None, min_length=1, max_length=30)
    language_family: str | None = Field(default=None, min_length=1, max_length=30)
    reason: str = Field(min_length=1, max_length=500)


def rejudge_languages(language, language_family):
    if language is not None:
        if language_family is not None or language not in ACTIVE_LANGUAGES:
            raise HTTPException(422, "재채점할 언어 또는 언어 묶음 하나를 선택해 주세요.")
        return (language,)
    if language_family is not None:
        if language_family not in LANGUAGE_FAMILIES:
            raise HTTPException(422, "지원하는 언어 묶음을 선택해 주세요.")
        return tuple(LANGUAGE_FAMILIES[language_family])
    return None


@router.get("/problems/{problem_id}/rejudge-preview")
def preview_problem_rejudge(
    problem_id: ProblemId, response: Response, db: Db, viewer: Member,
    language: Annotated[str | None, Query(max_length=30)] = None,
    language_family: Annotated[str | None, Query(max_length=30)] = None,
):
    if not can_rejudge(viewer):
        raise HTTPException(403, "문제집 재채점 권한이 필요합니다.")
    response.headers["Cache-Control"] = "private, no-store"
    db.execute("BEGIN")
    plan, _ = rejudging.plan_all(db, problem_id, languages=rejudge_languages(language, language_family))
    return {**plan, "language": language, "language_family": language_family}


@router.post("/problems/{problem_id}/rejudge", status_code=202)
def rejudge_problem(problem_id: ProblemId, body: RejudgeProblem, db: Db, viewer: Member):
    if not can_rejudge(viewer):
        raise HTTPException(403, "문제집 재채점 권한이 필요합니다.")
    identifier = rejudging.enqueue_all(
        db, problem_id, actor=viewer.account_id, reason=body.reason,
        expected_revision=body.expected_revision, expected_selection=body.expected_selection,
        languages=rejudge_languages(body.language, body.language_family),
    )
    result = rejudging.receipt(db, identifier)
    db.commit()
    return result


class RejudgeSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    expected_revision: int = Field(ge=1)
    expected_updated_at: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=500)


def can_rejudge(viewer):
    return bool(viewer and (viewer.is_service_master or (
        viewer.can_access_admin and "problems.rejudge" in viewer.permissions)))


def add_rejudge_controls(db, items, viewer):
    if not items or not can_rejudge(viewer):
        return
    # Keep the public feed unchanged for everyone else, and do one lookup per page.
    rows = db.execute(f"""
        SELECT submissions.id, publications.revision_number, submissions.problem_revision_id, submissions.lease_until,
               EXISTS(SELECT 1 FROM rejudge_items WHERE submission_id=submissions.id
                      AND status IN ('waiting','running')) AS pending
        FROM submissions JOIN publications ON publications.id=submissions.problem_id
        WHERE submissions.id IN (SELECT value FROM json_each(?))
          AND publications.status='approved' AND {PUBLIC_AUTHOR_SQL}
    """, (json.dumps([item["id"] for item in items]),))
    targets = {row["id"]: row for row in rows}
    timestamp = time.time()
    for item in items:
        row = targets.get(item["id"])
        if row is not None:
            item["rejudge"] = {
                "revision": row["revision_number"] or 1,
                "pending": bool(row["pending"]),
                "available": bool(row["problem_revision_id"] and item["rejudge_allowed"]
                                  and not row["pending"] and item["status"] in FINAL
                                  and row["lease_until"] <= timestamp and core_judge.enabled()),
            }


@router.post("/submissions/{submission_id}/rejudge", status_code=202)
def rejudge_submission(submission_id: str, body: RejudgeSubmission, db: Db, viewer: Member):
    if not can_rejudge(viewer):
        raise HTTPException(403, "문제집 재채점 권한이 필요합니다.")
    db.execute("BEGIN IMMEDIATE")
    sub = db.execute(f"""SELECT id,problem_id,problem_revision_id,status,lease_until,execution_id,
                         language,language_catalog,language_catalog_digest,updated_at
                         FROM submissions WHERE id=? AND {PUBLIC_AUTHOR_SQL}""", (submission_id,)).fetchone()
    if not sub:
        raise HTTPException(404, "제출을 찾을 수 없습니다.")
    if sub["updated_at"] != body.expected_updated_at:
        raise HTTPException(409, "제출 상태가 변경되었습니다. 새로고침 후 다시 시도해 주세요.")
    batch = db.execute("""SELECT operation_id FROM submission_batch_runs WHERE submission_id=?
                          ORDER BY batch_index LIMIT 1""", (submission_id,)).fetchone()
    result = rejudging.enqueue_single(
        db, sub, operation=batch["operation_id"] if batch else sub["execution_id"] or sub["id"],
        actor=viewer.account_id, reason=body.reason, expected_revision=body.expected_revision,
    )
    db.commit()
    return result


@router.get("/public/rejudges")
def public_rejudges(
    response: Response, db: Db,
    problem_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    limit: Annotated[int, Query(ge=1, le=30)] = 10,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    response.headers["Cache-Control"] = "no-store"
    return rejudge_history.requests(db, problem_id, limit, offset)


@router.get("/public/rejudges/{request_id}")
def public_rejudge_results(
    request_id: str, response: Response, db: Db, changed_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=50)] = 25,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    response.headers["Cache-Control"] = "no-store"
    data = rejudge_history.results(db, request_id, changed_only, limit, offset)
    for item in data["items"]:
        item["author_handle"] = public_handle(item["author_handle"])
        item["changed"] = bool(item["changed"])
    return data


@router.get("/public/submissions")
def public_submissions(
    db: Db, response: Response,
    viewer: Annotated[ProblemsUser | None, Depends(optional_problems_user)] = None,
    submission_id: Annotated[str | None, Query(pattern=r"^(?:[a-fA-F0-9]{32}|[0-9]{1,19})$")] = None,
    submission_number: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    problem_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    handle: Annotated[str | None, Query(max_length=24, pattern=r"^[A-Za-z0-9_.]{1,24}$")] = None,
    language: Annotated[str | None, Query(max_length=30)] = None,
    language_family: Annotated[str | None, Query(max_length=30)] = None,
    status: Annotated[str | None, Query(max_length=30)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30, offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    conditions,values = filter_conditions(handle=handle,language=language,language_family=language_family,status=status)
    conditions.extend(("publications.status='approved'", PUBLIC_AUTHOR_SQL))
    number_filter = int(submission_id) if submission_id and len(submission_id) != 32 else submission_number
    if submission_id and len(submission_id) != 32 and submission_number is not None and number_filter != submission_number:
        raise HTTPException(422,detail="제출 번호 필터가 서로 다릅니다.")
    if number_filter is not None:
        if not 1 <= number_filter <= 2**63-1:
            raise HTTPException(422,detail="제출 번호를 확인해 주세요.")
        conditions.append("sharing.submission_number=?")
        values.append(number_filter)
    uuid_filter = submission_id.lower() if submission_id and len(submission_id) == 32 else None
    for field, value in (("id", uuid_filter), ("problem_id", problem_id)):
        if value is not None:
            conditions.append(f"submissions.{field}=?")
            values.append(value)
    where = " WHERE " + " AND ".join(conditions)
    queue = judge_status.snapshot()
    db.execute("BEGIN")
    total = db.execute("SELECT count(*)" + PUBLIC_JOIN + where, values).fetchone()[0]
    columns = ",".join(f"submissions.{field}" for field in PUBLIC_FIELDS if field != "submission_number")
    columns += ",submissions.account_id," + submission_sharing.SHARING_COLUMNS
    rows = db.execute(
        "SELECT " + columns + """,publications.title AS problem_title,
            CASE WHEN submissions.status='runtime_error' THEN submissions.message END AS runtime_code,
            json_extract(publications.document, '$.difficulty') AS difficulty,
            json_type(publications.document, '$.difficulty_provisional') AS provisional_type,
            length(CAST(submissions.source_code AS BLOB)) AS source_length_bytes,
            (SELECT judge_spec FROM problem_revisions WHERE id=submissions.problem_revision_id
                     AND problem_id=submissions.problem_id) AS pinned_judge_spec,
            (SELECT number FROM problem_revisions WHERE id=submissions.problem_revision_id) AS problem_revision,
            """ + CORE_OPERATION + " AS core_operation_id"
        + PUBLIC_JOIN + where + " ORDER BY sharing.submission_number DESC LIMIT ? OFFSET ?",
        (*values, limit, offset),
    ).fetchall()
    counts = db.execute(f"""
        SELECT count(*) FILTER (WHERE submissions.status='waiting') AS waiting_count,
               count(*) FILTER (WHERE submissions.status IN ('preparing','judging')) AS active_count,
               count(*) FILTER (WHERE submissions.status='waiting' AND (
                   (submissions.run_id IS NULL AND NOT EXISTS (
                       SELECT 1 FROM submission_batch_runs WHERE submission_id=submissions.id))
                   OR (EXISTS (SELECT 1 FROM submission_batch_runs WHERE submission_id=submissions.id
                               AND status='pending' AND attempted=0)
                       AND NOT EXISTS (SELECT 1 FROM submission_batch_runs WHERE submission_id=submissions.id
                           AND (status IN ('waiting','preparing','judging') OR (status='pending' AND attempted=1))))
               )) AS pending_dispatch
        {PUBLIC_JOIN} WHERE publications.status='approved' AND {PUBLIC_AUTHOR_SQL} AND submissions.status IN {ACTIVE_SQL}
    """).fetchone()

    ahead = queue.waiting_count + counts["pending_dispatch"] if queue else 0
    time_to_start, reason = judge_status.estimate(queue, ahead)
    progress = submission_sharing.personal_progress(db, [row["problem_id"] for row in rows], viewer)
    tiers = account_badges(row["account_id"] for row in rows if public_handle(row["author_handle"]))
    items = []
    for row in rows:
        item = {
            **{field: row[field] for field in PUBLIC_FIELDS}, **language_metadata(row), "problem_id": str(row["problem_id"]),
            "problem_revision": row["problem_revision"],
            "author_handle": public_handle(row["author_handle"]),
            **badge(row["account_id"], public_handle(row["author_handle"])),
            **difficulty_fields(row["difficulty"], row["provisional_type"] == "true"),
            "problem_title": row["problem_title"], "source_length_bytes": row["source_length_bytes"],
            "estimated_start_seconds": None, "estimate_reason": None,
            **submission_sharing.source_access(row, viewer, solved=progress.get(row["problem_id"],{}).get("has_solved",False)),
        }
        with_tier(item, row["account_id"], tiers)
        if row["status"] in ACTIVE:
            for key in ("runtime_ms", "memory_kb", "score"):
                item[key] = None
        if item["status"] == "runtime_error":
            item["runtime_reason"] = public_runtime_reason(row["runtime_code"])
        if item["score"] is not None:
            item["max_score"] = submission_sharing.submission_maximum(row)
        items.append(item)
    difficulty.apply_assignments(items, "problem_id")
    estimate_rows(db,rows,items,queue)
    response.headers["Cache-Control"] = "no-store"
    add_rejudge_controls(db, items, viewer)
    return {
        "items": items, "total": total,
        "queue": {"waiting_count": max(counts["waiting_count"], queue.waiting_count) if queue else counts["waiting_count"],
                  "active_count": queue.active_count if queue else counts["active_count"],
                  "online_nodes": queue.online_nodes if queue else None,
                  "free_slots": queue.free_slots if queue else None,
                  "estimated_start_seconds": time_to_start, "estimate_reason": reason},
    }


@router.get("/submissions")
def history(
    db: Db, viewer: Member, problem_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    handle: Annotated[str | None, Query(max_length=24, pattern=r"^[A-Za-z0-9_.]{1,24}$")] = None,
    language: Annotated[str | None, Query(max_length=30)] = None,
    language_family: Annotated[str | None, Query(max_length=30)] = None,
    status: Annotated[str | None, Query(max_length=30)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20, offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    conditions,values = filter_conditions(handle=handle,language=language,language_family=language_family,status=status)
    conditions.append("submissions.account_id=?")
    values.append(viewer.account_id)
    if problem_id is not None:
        conditions.append("submissions.problem_id=?")
        values.append(problem_id)
    where = " WHERE " + " AND ".join(conditions)
    db.execute("BEGIN")
    total = db.execute("SELECT count(*) FROM submissions" + where, values).fetchone()[0]
    rows = db.execute(
        SELECT + where + " ORDER BY sharing.submission_number DESC LIMIT ? OFFSET ?",
        (*values, limit, offset),
    ).fetchall()
    items = tiered(rows, lambda row: view(row, viewer=viewer), "account_id")
    estimate_rows(db,rows,items,judge_status.snapshot() if any(row["status"]=="waiting" for row in rows) else None)
    add_rejudge_controls(db, items, viewer)
    return {"items": items, "total": total}


@router.get("/problems/{problem_id}/submissions")
def problem_history(
    problem_id: ProblemId, db: Db, response: Response,
    viewer: Annotated[ProblemsUser | None, Depends(optional_problems_user)],
    scope: Literal["mine", "all"] = "all",
    sort: Literal["latest", "shortest"] = "latest",
    submission_number: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    handle: Annotated[str | None, Query(max_length=24, pattern=r"^[A-Za-z0-9_.]{1,24}$")] = None,
    language: Annotated[str | None, Query(max_length=30)] = None,
    language_family: Annotated[str | None, Query(max_length=30)] = None,
    status: Annotated[str | None, Query(max_length=30)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    response.headers["Cache-Control"] = "private, no-store"
    if scope == "mine":
        if viewer is None:
            raise HTTPException(401, detail="ZOJ에 로그인해 주세요.")
        require_problems_user(viewer)
    db.execute("BEGIN")
    find_problem(db, problem_id)
    if sort == "shortest":
        if status not in (None, "accepted"):
            raise HTTPException(422, detail="숏 코딩 순은 정답 제출만 조회할 수 있습니다.")
        status = "accepted"
    conditions,values = filter_conditions(handle=handle,language=language,language_family=language_family,status=status)
    conditions.append("submissions.problem_id=?")
    values.append(problem_id)
    if submission_number is not None:
        conditions.append("sharing.submission_number=?")
        values.append(submission_number)
    if scope == "mine":
        conditions.append("submissions.account_id=?")
        values.append(viewer.account_id)
    else:
        conditions.append(PUBLIC_AUTHOR_SQL)
    where = " WHERE " + " AND ".join(conditions)
    total = db.execute("SELECT count(*) FROM submissions"+submission_sharing.SHARING_JOIN+where,values).fetchone()[0]
    order = "sharing.submission_number DESC"
    if sort == "shortest":
        order = "source_length_bytes ASC, " + order
    rows = db.execute(
        SELECT + where + " ORDER BY " + order + " LIMIT ? OFFSET ?", (*values,limit,offset)
    ).fetchall()
    solved = viewer is not None and submission_sharing.personal_progress(db,[problem_id],viewer)[problem_id]["has_solved"]
    items = tiered(rows, lambda row: view(row, viewer=viewer, solved=solved), "account_id")
    estimate_rows(db,rows,items,judge_status.snapshot() if any(row["status"]=="waiting" for row in rows) else None)
    add_rejudge_controls(db, items, viewer)
    result = {"items": items, "total": total}
    if scope == "all" and can_rejudge(viewer):
        result["bulk_rejudge"] = {"latest": rejudging.latest_bulk(db, problem_id)}
    return result


@router.get("/submissions/{submission_id}")
def detail(submission_id: str, db: Db, viewer: Member):
    db.execute("BEGIN")
    row = db.execute(SELECT + " WHERE submissions.id=?", (submission_id,)).fetchone()
    if not row:
        raise HTTPException(404, detail="제출 내역을 찾을 수 없습니다.")
    if row["account_id"] != viewer.account_id and not submission_sharing.can_manage_sources(viewer):
        if row["author_handle"] == SERVICE_HANDLE:
            raise HTTPException(404, detail="제출 내역을 찾을 수 없습니다.")
        find_problem(db,row["problem_id"])
    solved = submission_sharing.personal_progress(db,[row["problem_id"]],viewer)[row["problem_id"]]["has_solved"]
    access = submission_sharing.source_access(row,viewer,solved=solved)
    if not access["can_view_source"]:
        raise HTTPException(403,detail={"code":"submission_source_forbidden","message":
            "문제를 맞힌 후 공개된 제출 코드만 볼 수 있습니다."})
    result = with_tier(view(row, detail=True, viewer=viewer, solved=solved), row["account_id"])
    estimate_rows(db,[row],[result],judge_status.snapshot() if row["status"]=="waiting" else None)
    from .rejudging import owner_history
    if access["is_own"] or access["source_access_reason"] == "operator":
        result["previous_results"] = owner_history(db,submission_id)
    else:
        result["message"] = None
        result["previous_results"] = []
    return result


def lease_job():
    timestamp = time.time()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            f"""SELECT submissions.id,submissions.problem_id
               FROM submissions JOIN publications ON publications.id=submissions.problem_id
               WHERE submissions.status IN {ACTIVE_SQL} AND submissions.language_catalog='{CATALOG_ID}' AND submissions.language_catalog_digest='{CATALOG_DIGEST}' AND next_attempt_at<=? AND lease_until<=?
               ORDER BY next_attempt_at, submissions.created_at LIMIT 1""",
            (timestamp, timestamp),
        ).fetchone()
        if not row:
            return None
        revision = revisions.ensure_current_revision(db, row["problem_id"])
        revisions.pin_legacy_submissions(db, row["problem_id"], revision["id"])
        row = db.execute(
            """SELECT submissions.*,revision.digest,revision.document,revision.judge_spec,
                      revision.number AS problem_revision
               FROM submissions JOIN problem_revisions AS revision
                 ON revision.id=submissions.problem_revision_id AND revision.problem_id=submissions.problem_id
               WHERE submissions.id=?""", (row["id"],),
        ).fetchone()
        lease_until = timestamp + 300
        db.execute("UPDATE submissions SET lease_until=? WHERE id=?", (lease_until, row["id"]))
        return {**dict(row), "lease_until": lease_until}


def write_snapshot(target, job, spec):
    judge_batches.write_snapshot(target, job, spec)


def points_for(spec, run):
    subtasks = spec["subtasks"]
    status = run["status"]
    if not subtasks or status not in FINAL or status == "system_error":
        return None
    if status == "compile_error":
        return 0
    outcomes = {case["index"]: case["status"] for case in run.get("testcase_results", [])}
    expected = {case["index"] for case in spec["testcases"]}
    if set(outcomes) != expected or "system_error" in outcomes.values():
        raise ValueError("Incomplete judging evidence")
    return sum(group["points"] for group in subtasks
               if all(outcomes[index] == "accepted" for index in group["testcase_orders"]))


def update_job(job, updates):
    require_current_catalog(job)
    columns = ", ".join(f"{key}=?" for key in updates)
    with connect() as db:
        updated = db.execute(
            f"UPDATE submissions SET {columns}, updated_at=?, lease_until=0 WHERE id=? AND lease_until=?",
            (*updates.values(), now(), job["id"], job["lease_until"]),
        )
    if updated.rowcount and updates.get("status") in FINAL:
        solved_ac.judged(job["account_id"])


def problem_label(job):
    title = json.loads(job["document"]).get("title")
    return (job["problem_id"], title) if isinstance(title, str) and title.strip() else None


def request_run(job, spec):
    require_current_catalog(job)
    run_id = job["run_id"]
    if run_id:
        # Core uses the local submission ID as its idempotency key. Legacy
        # receipts have a different remote ID and must finish with that judge.
        if run_id == (job.get("execution_id") or job["id"]):
            return core_judge.get_run(run_id)
        return upstream.request(f"/runs/{run_id}", params={"account_id": job["account_id"]})

    with tempfile.TemporaryFile("w+b") as snapshot:
        write_snapshot(snapshot, job, spec)
        if core_judge.enabled():
            return core_judge.submit_snapshot(job.get("execution_id") or job["id"], snapshot,
                                              problem_label=problem_label(job),
                                              actor_account_id=job.get("execution_actor_id") or job["account_id"])
        return upstream.request(
            "/runs", "POST", timeout=120, params={"account_id": job["account_id"]},
            headers={"Content-Type": "application/zip"}, content=iter(lambda: snapshot.read(1024 * 1024), b""),
        )


def batch_rows(db, submission_id):
    return [dict(row) for row in db.execute(
        "SELECT * FROM submission_batch_runs WHERE submission_id=? ORDER BY batch_index", (submission_id,),
    )]


def prepare_batches(job, spec):
    require_current_catalog(job)
    with connect() as db:
        rows = batch_rows(db, job["id"])
    if rows:
        return rows
    # Planning reads the private archive outside SQLite's writer lock.
    planned = judge_batches.plan(job, spec)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT lease_until FROM submissions WHERE id=?", (job["id"],)).fetchone()
        if not row or row["lease_until"] != job["lease_until"]:
            return []
        if not batch_rows(db, job["id"]):
            db.executemany(
                """INSERT INTO submission_batch_runs(submission_id,batch_index,operation_id,case_orders)
                   VALUES (?,?,?,?)""",
                [(job["id"], item["batch_index"], item["operation_id"], json.dumps(item["case_orders"])) for item in planned],
            )
        return batch_rows(db, job["id"])


def save_batch(job, spec, batch, run, *, attempted=True):
    """Commit the receipt and parent progress together under the original lease."""
    require_current_catalog(job)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT lease_until FROM submissions WHERE id=?", (job["id"],)).fetchone()
        if not row or row["lease_until"] != job["lease_until"]:
            return
        db.execute(
            """UPDATE submission_batch_runs SET status=?,result=?,attempted=?
               WHERE submission_id=? AND batch_index=?""",
            (run["status"], json.dumps(run, separators=(",", ":")), int(attempted), job["id"], batch["batch_index"]),
        )
        if not spec["subtasks"] and run["status"] in FINAL - {"accepted"}:
            db.execute(
                """UPDATE submission_batch_runs SET status='skipped'
                   WHERE submission_id=? AND batch_index>? AND status='pending' AND attempted=0""",
                (job["id"], batch["batch_index"]),
            )
        rows = batch_rows(db, job["id"])
        aggregate = judge_batches.aggregate(spec, rows)
        next_pending = any(row["status"] == "pending" for row in rows)
        aggregate.update(next_attempt_at=time.time() + (0 if run["status"] in FINAL and next_pending else 3),
                         run_id=job.get("execution_id") or job["id"])
        columns = ",".join(f"{key}=?" for key in aggregate)
        db.execute(
            f"UPDATE submissions SET {columns},updated_at=?,lease_until=0 WHERE id=? AND lease_until=?",
            (*aggregate.values(), now(), job["id"], job["lease_until"]),
        )
    if aggregate["status"] in FINAL:
        solved_ac.judged(job["account_id"])


def fail_batches(job, spec, *, definitive=False):
    # No concurrent remote batches are launched: only the first unfinished one
    # is ever attempted. A deterministic local failure therefore leaves no
    # executing job behind when the remaining pending batches are terminated.
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT lease_until FROM submissions WHERE id=?", (job["id"],)).fetchone()
        if not row or row["lease_until"] != job["lease_until"]:
            return
        rows = batch_rows(db, job["id"])
        # An ambiguous POST or a currently executing job must still be polled;
        # never replace it with a fabricated final verdict.
        if not definitive and any(row["attempted"] and row["status"] not in FINAL for row in rows):
            db.execute("UPDATE submissions SET next_attempt_at=?,lease_until=0 WHERE id=?", (time.time() + 10, job["id"]))
            return
        db.execute(
            "UPDATE submission_batch_runs SET status='system_error',result=? WHERE submission_id=? AND status NOT IN ('accepted','wrong_answer','compile_error','runtime_error','time_limit_exceeded','memory_limit_exceeded','output_limit_exceeded','system_error')",
            (json.dumps({"status": "system_error", "progress_current": 0}), job["id"]),
        )
        db.execute(
            "UPDATE submissions SET status='system_error',score=NULL,message=?,updated_at=?,lease_until=0 WHERE id=?",
            ("채점 자료를 처리하지 못했습니다. 운영진에게 문의해 주세요.", now(), job["id"]),
        )
    solved_ac.judged(job["account_id"])


def process_batches(job, spec):
    rows = prepare_batches(job, spec)
    if not rows:
        return
    batch = next((row for row in rows if row["status"] not in FINAL and row["status"] != "skipped"), None)
    if batch is None:
        # Recovery for a worker that stopped after saving all batch receipts.
        update_job(job, {**judge_batches.aggregate(spec, rows), "run_id": job.get("execution_id") or job["id"]})
        return
    orders = json.loads(batch["case_orders"])
    run = None
    if batch["status"] != "pending" or batch["attempted"]:
        try:
            run = core_judge.get_run(batch["operation_id"])
        except HTTPException as exc:
            # A lost POST response may already have created the operation. Only
            # a definitive absence allows resending its identical snapshot.
            if exc.status_code != 404 or batch["status"] != "pending":
                raise
    if run is None:
        cached = core_judge.cached_hashes(judge_batches.batch_hashes(spec, orders), job_id=batch["operation_id"])
        with tempfile.TemporaryFile("w+b") as snapshot:
            judge_batches.write_snapshot(snapshot, job, spec, operation_id=batch["operation_id"],
                                         case_orders=orders, cached=cached)
            with connect() as db:
                result = db.execute(
                    """UPDATE submission_batch_runs SET attempted=1
                       WHERE submission_id=? AND batch_index=?
                       AND EXISTS (SELECT 1 FROM submissions WHERE id=? AND lease_until=?)""",
                    (job["id"], batch["batch_index"], job["id"], job["lease_until"]),
                )
                if not result.rowcount:
                    return
            actor = job.get("execution_actor_id") or job["account_id"]
            try:
                run = core_judge.submit_snapshot(batch["operation_id"], snapshot,
                                                 actor_account_id=actor, refs=bool(cached),
                                                 problem_label=problem_label(job))
            except HTTPException as exc:
                # Eviction after lookup or a Core rollback. A timeout is ambiguous
                # and must follow the normal get_run recovery path instead.
                reason = exc.detail.get("code") if isinstance(exc.detail, dict) else None
                if not cached or (exc.status_code, reason) not in {
                        (409, "artifact_missing"), (422, "invalid_snapshot")}:
                    raise
                snapshot.seek(0)
                snapshot.truncate()
                judge_batches.write_snapshot(snapshot, job, spec, operation_id=batch["operation_id"], case_orders=orders)
                run = core_judge.submit_snapshot(batch["operation_id"], snapshot, actor_account_id=actor,
                                                 problem_label=problem_label(job))
    save_batch(job, spec, batch, judge_batches.normalize(run, orders, scored=bool(spec["subtasks"])))


def process_one():
    job = lease_job()
    if not job:
        return False
    with connect() as db:
        has_batches = bool(batch_rows(db, job["id"]))
    batched = has_batches or (not job["run_id"] and core_judge.enabled())
    if not batched and datetime.fromisoformat(job["created_at"]) < datetime.now(timezone.utc) - timedelta(hours=2):
        update_job(job, {"status": "system_error", "message": "채점 요청 시간이 초과되었습니다. 다시 제출해 주세요."})
        return True
    spec = json.loads(job["judge_spec"])
    try:
        run = None
        if batched and not has_batches:
            # A previous release may have lost a successful POST response
            # before recording run_id. Preserve its original single snapshot
            # and ICPC evidence policy instead of reusing that operation ID
            # for a newly split snapshot.
            try:
                run = core_judge.get_run(job.get("execution_id") or job["id"])
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
            if run is not None:
                batched = False
                job["run_id"] = job.get("execution_id") or job["id"]
        if batched:
            process_batches(job, spec)
            return True
        run = run if run is not None else request_run(job, spec)
        status = "waiting" if run["status"] == "uploading" else run["status"]
        if status not in FINAL and status not in ACTIVE:
            status = "system_error"
        progress = run["progress_current"]
        update_job(job, {
            "status": status, "run_id": run["id"], "next_attempt_at": time.time() + 3,
            "progress_current": job["progress_current"] if progress is None else progress,
            "progress_total": run["progress_total"] or job["progress_total"],
            "runtime_ms": run["runtime_ms"], "memory_kb": run["memory_kb"],
            "score": points_for(spec, run),
            "message": (run.get("message") if status == "compile_error" else
                        public_runtime_reason(run.get("runtime_reason")) if status == "runtime_error" else None),
        })
    except HTTPException as exc:
        if exc.status_code == 503:
            update_job(job, {"next_attempt_at": time.time() + 10})
        elif batched:
            fail_batches(job, spec, definitive=True)
        else:
            update_job(job, {"status": "system_error", "message": "채점 요청을 처리할 수 없습니다. 다시 제출해 주세요."})
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        log.warning("Problems judge request failed: submission %s", job["id"])
        if batched:
            fail_batches(job, spec)
        else:
            update_job(job, {"status": "system_error", "message": "채점 요청을 처리할 수 없습니다. 다시 제출해 주세요."})
    return True


async def dispatch(stop: asyncio.Event):
    while not stop.is_set():
        try:
            processed = await asyncio.to_thread(process_one)
            if processed:
                continue
        except Exception:
            log.exception("Problems judge dispatcher could not access its queue")
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass
