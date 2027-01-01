import json
import sqlite3
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from problems_service import admin_history, core_judge, rejudging, revisions, submissions
from problems_service.config import settings
from problems_service.db import connect, init_db, now
from problems_service.main import app
from test_revisions import problem, submit, change_statement
from test_management import setup


def final(operation, *, status="accepted"):
    return {"id":operation,"status":status,"progress_current":2,"progress_total":2,"runtime_ms":7,"memory_kb":19,
            "testcase_results":[{"index":index,"status":status if index==1 else "accepted"} for index in (1,2)]}


def parent(identifier):
    with connect() as db:
        return dict(db.execute("SELECT * FROM submissions WHERE id=?", (identifier,)).fetchone())


@pytest.fixture
def completed(problem,monkeypatch):
    result=submit()
    monkeypatch.setattr(core_judge,"submit_snapshot",lambda op,snapshot,**kwargs:final(op,status="wrong_answer"))
    assert submissions.process_one()
    old=parent(result["id"])
    assert old["status"]=="wrong_answer" and old["score"]==0
    with connect() as db:
        batches=submissions.batch_rows(db,result["id"])
    changed=change_statement(statement="Updated version")
    return result["id"],old,batches,changed


def enqueue(expected=2,actor="manager"):
    with connect() as db:
        return rejudging.enqueue(db,1,expected_revision=expected,actor=actor,reason="테스트 보완 후 재채점")


def test_admin_submission_history_preserves_each_verdict_change(completed, monkeypatch):
    identifier, old, _, _ = completed

    def history(view, **params):
        body = admin_history.LogRequest(kind="execution", submission_filter=view, **params)
        with connect() as db:
            return admin_history.activity(body, db)["data"]

    original, = history("all")["items"]
    assert original["problem_title"] and original["problem_id"] == original["submission_number"] == 1
    assert original["verdict"] == "wrong_answer" and original["actor"] == old["account_id"]
    assert not history("rejudged")["items"]
    enqueue()
    assert history("active")["items"][0]["rejudge_status"] == "waiting"
    monkeypatch.setattr(core_judge, "submit_snapshot", lambda op, snapshot, **kwargs: final(op))
    assert rejudging.process_one() and submissions.process_one() and rejudging.process_one()
    monkeypatch.setattr(core_judge, "enabled", lambda: True)
    with connect() as db:
        sub = db.execute("SELECT * FROM submissions WHERE id=?", (identifier,)).fetchone()
        rejudging.enqueue_single(db, sub, operation=uuid4().hex, actor="manager", reason="확인")
    assert rejudging.process_one()
    assert history("active")["items"][0]["rejudge_scope"] == "single"
    assert rejudging.process_one() is False
    assert submissions.process_one() and rejudging.process_one()
    changed, = history("changed", problem_id=1)["items"]
    assert (changed["rejudge_scope"], changed["previous_status"], changed["verdict"]) == (
        "bulk", "wrong_answer", "accepted")
    assert not ({"receipt", "reason", "source_code", "execution_id"} & changed.keys())
    assert history("all")["items"] == [{**original, "verdict": "accepted"}]
    assert history("rejudged", limit=1)["more"]
    assert not history("rejudged", limit=1, offset=1)["more"]
    assert not history("active")["items"] and not history("issues")["items"]
    assert not history("changed", problem_id=2)["items"]
    public = TestClient(app)
    first = public.get("/api/public/rejudges").json()["items"]
    assert len(first) == 2
    bulk = next(row for row in first if row["rejudge_scope"] == "bulk")
    assert bulk["changed"] == 1 and sum(r["changed"] for r in first) == 1
    result, = public.get("/api/public/rejudges/" + bulk["request_id"]).json()["items"]
    assert (result["previous_status"], result["verdict"]) == ("wrong_answer", "accepted")


def test_public_rejudge_order_is_by_submission_number_across_pages(problem, monkeypatch):
    for verdict in ("wrong_answer", "accepted", "wrong_answer", "accepted"):
        submit()
        monkeypatch.setattr(core_judge, "submit_snapshot",
                            lambda op, snapshot, status=verdict, **kwargs: final(op, status=status))
        assert submissions.process_one()
    change_statement(statement="Corrected statement")
    batch = enqueue()
    monkeypatch.setattr(core_judge, "submit_snapshot", lambda op, snapshot, **kwargs: final(op))
    for _ in range(4):
        assert rejudging.process_one() and submissions.process_one() and rejudging.process_one()
    client = TestClient(app)

    def numbers(**params):
        rows = client.get(f"/api/public/rejudges/{batch}", params=params).json()["items"]
        return [row["submission_number"] for row in rows]

    assert numbers(limit=2) == [4, 3]
    assert numbers(limit=2, offset=2) == [2, 1]
    assert numbers(changed_only=True) == [3, 1]


def test_public_rejudge_history_only_includes_public_submissions(completed, monkeypatch):
    identifier, old, _, _ = completed
    path = "/api/public/rejudges"
    client = TestClient(app)
    batch = enqueue()
    detail = f"{path}/{batch}"
    group, = client.get(path).json()["items"]
    assert group["pending"] == group["total"] == 1
    assert group["reason"] == "테스트 보완 후 재채점" and group["target_revision"] == 2
    assert client.get(path + "?problem_id=2").json()["total"] == 0
    assert client.get(path + "?limit=999").status_code == 422
    assert client.get(detail + "?changed_only=true").json()["items"] == []
    assert rejudging.process_one()
    monkeypatch.setattr(core_judge, "submit_snapshot", lambda op, snapshot, **kwargs: final(op))
    assert submissions.process_one() and rejudging.process_one()
    assert client.get(path).json()["items"][0]["changed"] == 1
    response = client.get(detail + "?changed_only=true")
    assert response.headers["cache-control"] == "no-store"
    item, = response.json()["items"]
    assert (item["previous_status"], item["verdict"]) == ("wrong_answer", "accepted")
    assert (item["previous_score"], item["score"]) == (0, 100)
    assert (item["previous_revision"], item["submission_number"], item["author_handle"]) == (1, 1, "member")
    assert not ({"account_id", "actor", "execution_id", "receipt", "message", "source_code"} & item.keys())
    assert old["account_id"] not in response.text and identifier not in response.text
    with connect() as db:
        db.execute("UPDATE submissions SET status='wrong_answer', score=50")
    assert client.get(detail + "?changed_only=true").json()["items"][0]["score"] == 50
    with connect() as db:
        db.execute("UPDATE submissions SET score=0")
    assert client.get(detail + "?changed_only=true").json()["total"] == 0
    with connect() as db:
        db.execute("UPDATE submissions SET author_handle='ADMIN'")
    assert client.get(path).json() == client.get(detail).json() == {"items": [], "total": 0}
    with connect() as db:
        db.execute("UPDATE submissions SET author_handle='member'")
        db.execute("UPDATE publications SET status='rejected'")
    assert client.get(path).json() == client.get(detail).json() == {"items": [], "total": 0}


def test_rejudge_uses_new_core_ids_and_preserves_original_result_batches_and_owner(completed,monkeypatch):
    identifier,old,batches,target=completed
    request=enqueue()
    assert enqueue()==request
    assert rejudging.process_one()
    changed=parent(identifier)
    assert changed["id"]==identifier and changed["account_id"]==old["account_id"]
    assert changed["source_code"]==old["source_code"] and changed["created_at"]==old["created_at"]
    assert changed["execution_id"]!=identifier and changed["execution_actor_id"]=="manager"
    assert changed["status"]=="waiting" and changed["score"] is None
    assert changed["problem_revision_id"]==target["id"]
    with connect() as db:
        archived=dict(db.execute("SELECT * FROM submission_attempts").fetchone())
        assert archived["actor_id"]==old["account_id"]
        saved=json.loads(archived["receipt"])
        assert (saved["status"],saved["score"],saved["run_id"])==("wrong_answer",0,identifier)
        archived_batch=dict(db.execute("SELECT * FROM submission_attempt_batches").fetchone())
        assert archived_batch["operation_id"]==batches[0]["operation_id"]
        assert archived_batch["result"]==batches[0]["result"]
        assert submissions.batch_rows(db,identifier)==[]
        with pytest.raises(sqlite3.IntegrityError,match="immutable"):
            db.execute("UPDATE submission_attempts SET receipt='{}'")
    calls=[]
    def execute(operation,snapshot,**kwargs):
        calls.append((operation,kwargs["actor_account_id"]))
        return final(operation)
    monkeypatch.setattr(core_judge,"submit_snapshot",execute)
    assert submissions.process_one()
    assert calls==[(changed["execution_id"],"manager")]
    assert rejudging.process_one()
    current=parent(identifier)
    assert current["status"]=="accepted" and current["score"]==100
    with connect() as db:
        assert db.execute("SELECT count(*) FROM submissions").fetchone()[0]==1
        assert db.execute("SELECT submission_number FROM submission_sharing WHERE submission_id=?",
                          (identifier,)).fetchone()[0] == 1
        assert rejudging.receipt(db,request)["status"]=="completed"
        assert rejudging.receipt(db,request)["completed"]==1
        history=rejudging.owner_history(db,identifier)
        assert history[0]["status"]=="wrong_answer" and history[0]["problem_revision"]==1
        assert all(key not in history[0] for key in ("run_id","actor","reason","execution_id"))
    empty=enqueue()
    with connect() as db:
        assert rejudging.receipt(db,empty)["total"]==0


def test_second_new_revision_preserves_previous_manager_and_all_actor_links(completed,monkeypatch):
    identifier,old,batches,target=completed
    request=enqueue(actor="manager-one")
    assert rejudging.process_one()
    first_execution=parent(identifier)["execution_id"]
    monkeypatch.setattr(core_judge,"submit_snapshot",lambda op,snapshot,**kwargs:final(op))
    assert submissions.process_one()
    assert rejudging.process_one()
    with connect() as db:
        revisions.update_statement(db,1,expected_revision=2,changes={"statement":"Third"},actor="manager-two",reason="r")
    enqueue(expected=3,actor="manager-two")
    assert rejudging.process_one()
    assert parent(identifier)["execution_id"] not in {identifier,first_execution}
    monkeypatch.setattr(settings,"core_admin_token",SecretStr("lookup-key-"+"a"*32))
    client=TestClient(app)
    response=client.post("/api/internal/core-admin/judge-actors",json={"job_ids":[identifier,first_execution]},headers={"Authorization":"Bearer "+settings.core_admin_token.get_secret_value()})
    actors=response.json()["data"]["submissions"]
    assert actors[identifier]["account_id"]==old["account_id"]
    assert actors[first_execution]["account_id"]=="manager-one"
    with connect() as db:
        assert db.execute("SELECT count(*) FROM submission_attempts").fetchone()[0]==2


def test_newer_target_is_retained_while_the_previous_rejudge_is_running(completed,monkeypatch):
    identifier,old,batches,target=completed
    first=enqueue(actor="manager-one")
    assert rejudging.process_one()
    first_execution=parent(identifier)["execution_id"]
    with connect() as db:
        revisions.update_statement(db,1,expected_revision=2,changes={"statement":"Third"},actor="manager-two",reason="r")
    second=enqueue(expected=3,actor="manager-two")
    with connect() as db:
        assert rejudging.receipt(db,second)["total"]==1
        assert db.execute("SELECT count(*) FROM rejudge_items WHERE status IN ('waiting','running')").fetchone()[0]==2
    assert rejudging.process_one() is False
    assert parent(identifier)["execution_id"]==first_execution
    monkeypatch.setattr(core_judge,"submit_snapshot",lambda op,snapshot,**kwargs:final(op))
    assert submissions.process_one()
    assert rejudging.process_one()  # Retire the r2 receipt first.
    assert rejudging.process_one()  # Start the queued r3 execution.
    second_execution=parent(identifier)["execution_id"]
    assert second_execution not in {identifier,first_execution}
    assert parent(identifier)["problem_revision_id"]!=target["id"]
    assert submissions.process_one()
    assert rejudging.process_one()
    with connect() as db:
        assert rejudging.receipt(db,first)["status"]=="completed"
        assert rejudging.receipt(db,second)["status"]=="completed"
        assert [row["problem_revision"] for row in rejudging.owner_history(db,identifier)]==[2,1]
        assert db.execute("SELECT count(*) FROM submission_attempts").fetchone()[0]==2


def test_active_target_index_migration_preserves_a_queued_execution(completed):
    identifier,old,batches,target=completed
    enqueue()
    assert rejudging.process_one()
    execution=parent(identifier)["execution_id"]
    with connect() as db:
        db.execute("DROP INDEX rejudge_one_active_target")
        db.execute("ALTER TABLE rejudge_items DROP COLUMN target_revision_id")
        db.execute("CREATE UNIQUE INDEX rejudge_one_active_submission ON rejudge_items(submission_id) WHERE status IN ('waiting','running')")
    init_db()
    assert parent(identifier)["execution_id"]==execution
    with connect() as db:
        assert db.execute("SELECT target_revision_id FROM rejudge_items").fetchone()[0]==target["id"]
        assert db.execute("SELECT count(*) FROM submission_attempts").fetchone()[0]==1
        current = revisions.ensure_current_revision(db,1)["number"]
        revisions.update_statement(db,1,expected_revision=current,changes={"statement":"Newer"},actor="m",reason="r")
    newer=enqueue(expected=current+1)
    with connect() as db:
        assert rejudging.receipt(db,newer)["total"]==1
        assert db.execute("PRAGMA foreign_key_check").fetchall()==[]


def test_inflight_old_revision_finishes_before_being_rejudged(problem,monkeypatch):
    result=submit()
    monkeypatch.setattr(core_judge,"submit_snapshot",lambda op,snapshot,**kwargs:{"id":op,"status":"judging","progress_current":1,"progress_total":2})
    assert submissions.process_one()
    change_statement(statement="New")
    request=enqueue()
    assert rejudging.process_one() is False
    assert parent(result["id"])["execution_id"] is None
    with connect() as db:
        assert db.execute("SELECT count(*) FROM submission_attempts").fetchone()[0]==0
        db.execute("UPDATE submissions SET next_attempt_at=0")
    monkeypatch.setattr(core_judge,"get_run",lambda op:final(op))
    assert submissions.process_one()
    assert parent(result["id"])["status"]=="accepted"
    assert rejudging.process_one()
    assert parent(result["id"])["execution_id"] is not None
    with connect() as db:
        assert rejudging.receipt(db,request)["active"]==1


def test_archive_and_execution_start_are_atomic_on_worker_failure(completed,monkeypatch):
    identifier,old,batches,target=completed
    enqueue()
    original=rejudging._archive
    def interrupted(*args):
        original(*args)
        raise ValueError("simulated process stop before commit")
    monkeypatch.setattr(rejudging,"_archive",interrupted)
    with pytest.raises(ValueError,match="simulated"):
        rejudging.process_one()
    assert parent(identifier)==old
    with connect() as db:
        assert db.execute("SELECT count(*) FROM submission_attempts").fetchone()[0]==0
        assert submissions.batch_rows(db,identifier)==batches
    monkeypatch.setattr(rejudging,"_archive",original)
    assert rejudging.process_one()
    assert parent(identifier)["execution_id"] is not None


def test_rejudge_backpressure_keeps_foreground_capacity(completed):
    identifier,old,batches,target=completed
    with connect() as db:
        for _ in range(5):
            db.execute("""INSERT INTO submissions(id,problem_id,account_id,language,source_code,created_at,updated_at,status,problem_revision_id)
                          VALUES(?,1,'user','python311','print(1)',?,?,'accepted',?)""", (uuid4().hex,now(),now(),old["problem_revision_id"]))
    request=enqueue()
    for _ in range(4):
        assert rejudging.process_one()
    assert rejudging.process_one() is False
    with connect() as db:
        receipt=rejudging.receipt(db,request)
        assert (receipt["total"],receipt["active"],receipt["completed"])==(6,4,0)
        assert db.execute("SELECT count(*) FROM submission_attempts").fetchone()[0]==4


def test_failed_new_attempt_is_reported_without_destroying_old_result(completed,monkeypatch):
    identifier,old,batches,target=completed
    request=enqueue()
    assert rejudging.process_one()
    monkeypatch.setattr(core_judge,"submit_snapshot",lambda op,snapshot,**kwargs:final(op,status="system_error"))
    assert submissions.process_one()
    assert rejudging.process_one()
    with connect() as db:
        receipt=rejudging.receipt(db,request)
        assert receipt["failed"]==1 and receipt["completed"]==1 and receipt["status"]=="completed"
        assert rejudging.owner_history(db,identifier)[0]["status"]=="wrong_answer"


def test_rejudge_conflicts_and_overlapping_requests_are_bounded(completed):
    request=enqueue()
    other=enqueue(actor="different-manager")
    with connect() as db:
        assert rejudging.receipt(db,other)["total"]==0
        assert rejudging.receipt(db,request)["total"]==1
    with connect() as db,pytest.raises(HTTPException) as error:
        rejudging.enqueue(db,1,expected_revision=1,actor="manager",reason="r")
    assert error.value.status_code==409


def test_rejudge_http_scope_and_own_receipt_have_no_implicit_judge_access(setup,monkeypatch):
    client,access,*_=setup
    monkeypatch.setattr(core_judge,"enabled",lambda:True)
    assert client.get("/api/internal/core-admin/problems/1").status_code==200
    with connect() as db:
        revision=db.execute("SELECT current_revision_id FROM publications WHERE id=1").fetchone()[0]
        db.execute("""INSERT INTO submissions(id,problem_id,account_id,language,source_code,created_at,updated_at,status,problem_revision_id)
                      VALUES(?,1,'owner','python311','print(1)',?,?,'accepted',?)""",(uuid4().hex,now(),now(),revision))
    assert client.patch("/api/internal/core-admin/problems/1/statement",json={"expected_revision":1,"reason":"r","changes":{"statement":"new"}}).status_code==200
    access["permissions"]={"problems.rejudge"}
    base="/api/internal/core-admin/problems/1/rejudge"
    response=client.post(base,json={"expected_revision":2,"reason":"수동 재채점"})
    assert response.status_code==202,response.text
    job=response.json()["data"]
    assert job["total"]==1 and job["target_revision"]==2 and job["status"]=="queued"
    assert client.get(base+"/"+job["id"]).status_code==200
    assert client.get("/api/internal/core-admin/problems/1/judge").status_code==403
    assert client.post(base,json={"expected_revision":1,"reason":"stale"}).status_code==409
    assert client.post(base,json={"expected_revision":True,"reason":"invalid"}).status_code==422
    access["account_id"]="other"
    assert client.get(base+"/"+job["id"],headers={"X-Core-Admin-Actor":"other"}).status_code==403
    access["permissions"].add("problems.judge.view")
    assert client.get(base+"/"+job["id"],headers={"X-Core-Admin-Actor":"other"}).status_code==200
    access["permissions"]={"problems.judge.view"}
    assert client.get(base+"/"+job["id"],headers={"X-Core-Admin-Actor":"other"}).status_code==403


def test_core_admin_inspection_retries_only_one_on_same_revision(problem, monkeypatch):
    monkeypatch.setattr(settings, "core_admin_token", SecretStr("q"*40))
    monkeypatch.setattr(core_judge, "submit_snapshot",lambda op,snapshot,**kwargs:final(op))
    first, other = submit()["id"], submit()["id"]
    assert submissions.process_one() and submissions.process_one()
    path = "/api/internal/core-admin/judge-"
    body = {"operation":first, "case_index":2}
    client = TestClient(app)
    assert client.post(path+"inspection", json=body).status_code == 401
    client.headers["Authorization"] = "Bearer "+"q"*40
    def inspect(**changes):
        return client.post(path+"inspection",json={**body, **changes})
    assert inspect(case_index=3).status_code == 404
    assert inspect(source_sha="0"*64).status_code == 409
    info = inspect().json()["data"]
    assert "input" not in inspect(case_index=None).json()["data"]
    assert info["source_code"]=="print(1)" and info["input"]["text"]=="Original2input"
    assert info["expected"]["text"]=="Original2output" and not info["reason_disabled"]
    payload = {**body,"actor_id":"operator","reason":"확인"}
    response = client.post(path+"rejudge",json=payload)
    assert response.status_code==202, response.text
    assert client.post(path+"rejudge",json=payload).status_code==409
    assert rejudging.process_one()
    assert parent(first)["status"]=="waiting" and parent(other)["status"]=="accepted"
    assert submissions.process_one() and rejudging.process_one()
    assert parent(first)["execution_id"] != first and parent(first)["execution_actor_id"]=="operator"
    assert inspect().json()["data"]["reason_disabled"]
    assert client.post(path+"rejudge",json=payload).status_code==409
    assert inspect().json()["data"]["version"] == 1
