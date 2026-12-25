from .submission_catalog import current as current_catalog, metadata as language_metadata
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST
"""Bounded manual rejudging with immutable previous execution receipts."""

import asyncio
import json
import logging
import time
from uuid import uuid4

from fastapi import HTTPException

from . import core_judge, revisions
from .db import connect, now


FINAL = {"accepted","wrong_answer","compile_error","runtime_error","time_limit_exceeded",
         "memory_limit_exceeded","output_limit_exceeded","system_error"}
ACTIVE = {"waiting","preparing","judging"}
MAX_ACTIVE_REJUDGES = 4
log = logging.getLogger(__name__)


def enqueue(db, problem_id, *, expected_revision, actor, reason):
    if not core_judge.enabled():
        raise HTTPException(503, "공용 채점 연결을 확인해 주세요.")
    if not isinstance(reason,str) or not reason.strip() or len(reason)>2000:
        raise HTTPException(422, "재채점 사유를 입력해 주세요.")
    if type(expected_revision) is not int or expected_revision<1 or not isinstance(actor,str) or not actor.strip() or len(actor)>128:
        raise HTTPException(422,"문제 버전과 실행자를 확인해 주세요.")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    publication = db.execute("SELECT * FROM publications WHERE id=? AND status='approved'", (problem_id,)).fetchone()
    if not publication:
        raise HTTPException(404, "공개된 문제를 찾을 수 없습니다.")
    target = revisions.ensure_current_revision(db,problem_id)
    revisions.pin_legacy_submissions(db,problem_id,target["id"])
    if target["number"] != expected_revision:
        raise HTTPException(409, "문제 버전이 변경되었습니다.")
    existing = db.execute("SELECT id FROM rejudge_requests WHERE problem_id=? AND target_revision_id=? AND actor=? AND status IN ('queued','running') AND NOT EXISTS(SELECT 1 FROM submission_rejudges WHERE request_id=rejudge_requests.id) ORDER BY created_at DESC LIMIT 1",
                          (problem_id,target["id"],actor)).fetchone()
    if existing:
        return existing["id"]
    # Capture the target set once. A submission already pinned to this revision
    # is never run again, and overlapping requests cannot start it twice.
    rows = db.execute("""SELECT submissions.id,submissions.language,submissions.language_catalog,submissions.language_catalog_digest FROM submissions
             JOIN problem_revisions AS revision ON revision.id=submissions.problem_revision_id
             WHERE submissions.problem_id=? AND revision.number<?
               AND NOT EXISTS(SELECT 1 FROM rejudge_items WHERE submission_id=submissions.id
                              AND target_revision_id=? AND status IN ('waiting','running'))""",
             (problem_id,target["number"],target["id"])).fetchall()
    identifier,timestamp=uuid4().hex,now()
    skipped_legacy = sum(not current_catalog(row) for row in rows)
    rows = [row for row in rows if current_catalog(row)]
    if not rows and skipped_legacy:
        raise HTTPException(409, detail={"code":"legacy_submission_immutable", "message":"선택한 제출은 이전 채점 환경의 기록으로 보존되며 재채점할 수 없습니다.", "skipped_legacy":skipped_legacy})
    db.execute("INSERT INTO rejudge_requests VALUES(?,?,?,?,?,?,?,?)",
               (identifier,problem_id,target["id"],actor,reason.strip(),"queued" if rows else "completed",timestamp,timestamp))
    db.execute("INSERT INTO rejudge_legacy_skips(request_id,skipped_count) VALUES(?,?)", (identifier,skipped_legacy))
    db.executemany("INSERT INTO rejudge_items(request_id,submission_id,execution_id,target_revision_id,status) VALUES(?,?,?,?,'waiting')",
                   [(identifier,row["id"],uuid4().hex,target["id"]) for row in rows])
    return identifier


def receipt(db, identifier):
    row = db.execute("SELECT request.*,revision.number FROM rejudge_requests AS request JOIN problem_revisions AS revision ON revision.id=request.target_revision_id WHERE request.id=?", (identifier,)).fetchone()
    if not row:
        raise HTTPException(404, "재채점 요청을 찾을 수 없습니다.")
    counts = dict(db.execute("SELECT status,count(*) FROM rejudge_items WHERE request_id=? GROUP BY status", (identifier,)))
    legacy = db.execute("SELECT skipped_count FROM rejudge_legacy_skips WHERE request_id=?", (identifier,)).fetchone()
    return {"skipped_legacy":legacy[0] if legacy else 0,"legacy_skip_reason":"legacy_submission_immutable" if legacy and legacy[0] else None,"id":row["id"],"problem_id":str(row["problem_id"]),"target_revision":row["number"],
            "status":row["status"],"total":sum(counts.values()),
            "completed":sum(counts.get(status,0) for status in ("completed","skipped","failed")),
            "skipped":counts.get("skipped",0),"failed":counts.get("failed",0),"active":counts.get("running",0),
            "created_at":row["created_at"],"updated_at":row["updated_at"]}


def _refresh(db, request_id):
    pending = db.execute("SELECT count(*) FROM rejudge_items WHERE request_id=? AND status IN ('waiting','running')", (request_id,)).fetchone()[0]
    db.execute("UPDATE rejudge_requests SET status=?,updated_at=? WHERE id=?", ("running" if pending else "completed",now(),request_id))


def _archive(db, parent, request_id):
    saved = {key:parent[key] for key in ("status","run_id","progress_current","progress_total","runtime_ms","memory_kb","score","message","created_at","updated_at","execution_started_at")}
    saved.update(language_metadata(parent))
    saved["language"] = parent["language"]
    cursor = db.execute("""INSERT INTO submission_attempts(submission_id,execution_id,actor_id,problem_revision_id,receipt,archived_at,rejudge_request_id)
               VALUES(?,?,?,?,?,?,?)""", (parent["id"],parent["execution_id"] or parent["id"],parent["execution_actor_id"] or parent["account_id"],parent["problem_revision_id"],json.dumps(saved),now(),request_id))
    db.execute("""INSERT INTO submission_attempt_batches(attempt_id,operation_id,batch_index,case_orders,status,attempted,result)
                  SELECT ?,operation_id,batch_index,case_orders,status,attempted,result FROM submission_batch_runs WHERE submission_id=?""", (cursor.lastrowid,parent["id"]))
    db.execute("DELETE FROM submission_batch_runs WHERE submission_id=?", (parent["id"],))


def process_one():
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        # Complete existing executions before starting new ones. Old in-flight
        # submissions keep their original Core jobs until they are terminal.
        rows = db.execute("""SELECT item.*,request.target_revision_id,request.actor FROM rejudge_items AS item
              JOIN rejudge_requests AS request ON request.id=item.request_id
              JOIN submissions ON submissions.id=item.submission_id
              WHERE request.status IN ('queued','running') AND (
                (item.status='running' AND (submissions.status NOT IN ('waiting','preparing','judging') OR submissions.execution_id IS NOT item.execution_id))
                OR (item.status='waiting' AND submissions.status NOT IN ('waiting','preparing','judging') AND submissions.lease_until<=?))
              ORDER BY CASE item.status WHEN 'running' THEN 0 ELSE 1 END,request.created_at LIMIT 1""", (time.time(),)).fetchall()
        if not rows:
            return False
        item = rows[0]
        parent = db.execute("SELECT * FROM submissions WHERE id=?", (item["submission_id"],)).fetchone()
        if not current_catalog(parent):
            db.execute("UPDATE rejudge_items SET status='skipped',finished_at=? WHERE request_id=? AND submission_id=?", (now(),item["request_id"],item["submission_id"]))
            _refresh(db,item["request_id"])
            return True
        if item["status"]=="running":
            state = "completed" if parent["execution_id"]==item["execution_id"] and parent["status"] in FINAL-{ "system_error" } else "failed"
            db.execute("UPDATE rejudge_items SET status=?,finished_at=? WHERE request_id=? AND submission_id=?",
                       (state,now(),item["request_id"],item["submission_id"]))
            _refresh(db,item["request_id"])
            return True
        active = db.execute("SELECT count(*) FROM rejudge_items WHERE status='running'").fetchone()[0]
        global_pending = db.execute("SELECT count(*) FROM submissions WHERE status IN ('waiting','preparing','judging')").fetchone()[0]
        if active>=MAX_ACTIVE_REJUDGES or global_pending>=256:
            return False
        target = db.execute("SELECT * FROM problem_revisions WHERE id=?", (item["target_revision_id"],)).fetchone()
        previous = db.execute("SELECT number FROM problem_revisions WHERE id=?", (parent["problem_revision_id"],)).fetchone()
        single = db.execute("SELECT 1 FROM submission_rejudges WHERE request_id=?", (item["request_id"],)).fetchone()
        if previous["number"] > target["number"] or (previous["number"] == target["number"] and not single):
            db.execute("UPDATE rejudge_items SET status='skipped',finished_at=? WHERE request_id=? AND submission_id=?", (now(),item["request_id"],item["submission_id"]))
        else:
            _archive(db,parent,item["request_id"])
            timestamp=now()
            db.execute("""UPDATE submissions SET problem_revision_id=?,execution_id=?,execution_actor_id=?,execution_started_at=?,
                        status='waiting',run_id=NULL,next_attempt_at=0,lease_until=0,progress_current=0,progress_total=?,
                        runtime_ms=NULL,memory_kb=NULL,score=NULL,message=NULL,updated_at=? WHERE id=?""",
                       (target["id"],item["execution_id"],item["actor"],timestamp,len(json.loads(target["judge_spec"])["testcases"]),timestamp,parent["id"]))
            db.execute("UPDATE rejudge_items SET status='running' WHERE request_id=? AND submission_id=?", (item["request_id"],item["submission_id"]))
        _refresh(db,item["request_id"])
        return True


def owner_history(db, submission_id):
    rows = db.execute("""SELECT attempt.*,revision.number,submission.language AS original_language FROM submission_attempts AS attempt
            JOIN problem_revisions AS revision ON revision.id=attempt.problem_revision_id
            JOIN submissions AS submission ON submission.id=attempt.submission_id
            WHERE submission_id=? ORDER BY attempt.id DESC""", (submission_id,)).fetchall()
    result = []
    for row in rows:
        saved = json.loads(row["receipt"])
        saved.setdefault("language", row["original_language"])
        result.append({"problem_revision":row["number"], "language":saved["language"],
            **{key:value for key,value in saved.items() if key in {
                "status","runtime_ms","memory_kb","score","created_at","updated_at","execution_started_at"}},
            **language_metadata(saved)})
    return result


async def dispatch(stop):
    while not stop.is_set():
        try:
            if await asyncio.to_thread(process_one):
                continue
        except Exception:
            log.exception("Manual rejudge scheduler could not access its queue")
        try:
            await asyncio.wait_for(stop.wait(),timeout=1)
        except TimeoutError:
            pass
