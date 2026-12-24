from problems_service.judge_catalog import CATALOG_ID, CATALOG_DIGEST
import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from io import BytesIO
from uuid import uuid4
import zipfile

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest
from starlette.requests import Request

from problems_service import core_judge, judge_batches as batches, judge_status, publications, submissions
from problems_service.config import settings
from problems_service.db import connect, init_db, now
from problems_service.main import app


@pytest.fixture
def suite(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(core_judge, "enabled", lambda: True)
    monkeypatch.setattr(core_judge, "get_run", lambda operation: (_ for _ in ()).throw(HTTPException(404)))
    monkeypatch.setattr(batches, "MAX_CONTENT_BYTES", 80)
    init_db()
    digest = hashlib.sha256(b"archive").hexdigest()
    cases = []
    with zipfile.ZipFile(publications.archive_path(digest), "w") as archive:
        for index in range(1, 5):
            values = {"input": bytes([index]) * 16, "output": bytes([index + 10]) * 16}
            case = {"index": index}
            for kind, data in values.items():
                path = f"data/{index}.{kind}"
                archive.writestr(path, data)
                case[kind] = path
                case["input_sha" if kind == "input" else "answer_sha"] = hashlib.sha256(data).hexdigest()
            cases.append(case)
    spec = {"testcases": cases, "resources": [], "language_resource_limits": {}, "subtasks": []}
    document = {"time_limit_ms": 1000, "memory_limit_mb": 64}
    job = {"language_catalog": CATALOG_ID, "language_catalog_digest": CATALOG_DIGEST, "id": uuid4().hex, "problem_id": 1, "account_id": str(uuid4()), "language": "python311",
           "digest": digest, "source_code": "print(1)", "document": json.dumps(document)}
    with connect() as db:
        db.execute("""INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,
                    author_name,title,document,judge_spec,status,requested_at)
                    VALUES(1,'editor','source',1,?,'author','author','Example',?,?,'approved',?)""",
                   (digest, job["document"], json.dumps(spec), now()))
        db.execute("""INSERT INTO submissions(id,problem_id,account_id,language,source_code,created_at,updated_at,progress_total)
                      VALUES(?,1,?,?,?, ?,?,4)""",
                   (job["id"], job["account_id"], job["language"], job["source_code"], now(), now()))
    return job, spec


def parent(job):
    with connect() as db:
        return dict(db.execute("SELECT * FROM submissions WHERE id=?", (job["id"],)).fetchone())


def rows(job):
    with connect() as db:
        return submissions.batch_rows(db, job["id"])


def tick(job):
    with connect() as db:
        db.execute("UPDATE submissions SET next_attempt_at=0 WHERE id=?", (job["id"],))
    assert submissions.process_one()


def receipt(operation, orders, statuses=None, *, status=None):
    statuses = statuses or ["accepted"] * len(orders)
    return {"id": operation, "status": status or next((s for s in statuses if s != "accepted"), "accepted"),
            "progress_current": len(orders), "progress_total": len(orders), "runtime_ms": max(orders) * 3,
            "memory_kb": max(orders) * 10, "message": "compiler diagnostic" if status == "compile_error" else None,
            "testcase_results": [] if status in {"compile_error", "system_error"} else
            [{"index": index, "status": value} for index, value in zip(orders, statuses)]}


def test_plan_uses_unique_blobs_and_editor_bounds(suite, monkeypatch):
    job, spec = suite
    assert [p["case_orders"] for p in batches.plan(job, spec)] == [[1, 2], [3, 4]]
    assert len({p["operation_id"] for p in batches.plan(job, spec)}) == 2
    assert batches.plan(job, spec) == batches.plan(job, spec)
    # Reusing a testcase blob is counted once, exactly as in Editor.
    shared = {**spec, "testcases": [spec["testcases"][0], {**spec["testcases"][0], "index": 2}]}
    monkeypatch.setattr(batches, "MAX_CONTENT_BYTES", 40)
    assert batches.plan(job, shared)[0]["case_orders"] == [1, 2]
    monkeypatch.setattr(batches, "MAX_CONTENT_BYTES", 39)
    with pytest.raises(ValueError, match="508 MiB"):
        batches.plan(job, shared)
    monkeypatch.setattr(batches, "MAX_FILE_BYTES", 15)
    with pytest.raises(ValueError, match="128 MiB"):
        batches.plan(job, spec)


def test_snapshot_is_bounded_complete_and_repeatable(suite, monkeypatch):
    job, spec = suite
    plan = batches.plan(job, spec)
    snapshots = []
    for _ in range(2):
        file = BytesIO()
        batches.write_snapshot(file, job, spec, operation_id=plan[1]["operation_id"], case_orders=[3, 4])
        snapshots.append(file.getvalue())
    assert snapshots[0] == snapshots[1]
    with zipfile.ZipFile(BytesIO(snapshots[0])) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert not manifest["collect_all_results"] and manifest["operation_id"] == plan[1]["operation_id"]
        assert [case["index"] for case in manifest["testcases"]] == [3, 4]
        assert all(item.compress_type == zipfile.ZIP_DEFLATED for item in archive.infolist())
        assert sum(item.file_size for item in archive.infolist() if item.filename.startswith("blobs/")) <= 80
    monkeypatch.setattr(batches, "MAX_MANIFEST_BYTES", 1)
    with pytest.raises(ValueError, match="manifest"):
        batches.write_snapshot(BytesIO(), job, spec, case_orders=[1])
    monkeypatch.setattr(batches, "MAX_MANIFEST_BYTES", 2 * 1024**2)
    monkeypatch.setattr(batches, "MAX_ARCHIVE_BYTES", 1)
    with pytest.raises(ValueError, match="512 MiB"):
        batches.write_snapshot(BytesIO(), job, spec, case_orders=[1])


@pytest.mark.parametrize("mode", ["icpc", "ioi"])
def test_only_scored_problems_continue_to_other_batches_on_wa(suite, monkeypatch, mode):
    job, spec = suite
    if mode == "ioi":
        spec["subtasks"] = [{"points": 40, "testcase_orders": [1, 3]}, {"points": 60, "testcase_orders": [2, 4]}]
        with connect() as db:
            db.execute("UPDATE publications SET judge_spec=?", (json.dumps(spec),))
    submitted = []

    def submit(operation, snapshot, **kw):
        with zipfile.ZipFile(snapshot) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            assert manifest["collect_all_results"] is (mode == "ioi")
            orders = [case["index"] for case in manifest["testcases"]]
        submitted.append(orders)
        return receipt(operation, orders, ["accepted", "wrong_answer"] if orders == [1, 2] else None)

    monkeypatch.setattr(core_judge, "submit_snapshot", submit)
    tick(job)
    if mode == "icpc":
        assert submitted == [[1, 2]]
        assert parent(job)["status"] == "wrong_answer"
        assert parent(job)["progress_current"] == 2
        assert rows(job)[1]["status"] == "skipped"
        return
    assert parent(job)["status"] == "waiting" and parent(job)["score"] is None
    assert parent(job)["progress_current"] == 2
    # A fresh worker can recover the persisted plan, independently of limits
    # changing or process memory being discarded between invocations.
    monkeypatch.setattr(batches, "plan", lambda *a: pytest.fail("replanned persisted batches"))
    tick(job)
    result = parent(job)
    assert submitted == [[1, 2], [3, 4]]
    assert result["status"] == "wrong_answer" and result["progress_current"] == result["progress_total"] == 4
    assert result["score"] == (40 if mode == "ioi" else None)
    assert (result["runtime_ms"], result["memory_kb"]) == (12, 40)


@pytest.mark.parametrize("failure", ["compile_error", "system_error"])
def test_compile_and_system_errors_never_expose_partial_score(suite, monkeypatch, failure):
    job, spec = suite
    spec["subtasks"] = [{"points": 100, "testcase_orders": [1, 2, 3, 4]}]
    with connect() as db:
        db.execute("UPDATE publications SET judge_spec=?", (json.dumps(spec),))
    calls = []

    def submit(operation, snapshot, **kw):
        orders = [case["index"] for case in json.loads(zipfile.ZipFile(snapshot).read("manifest.json"))["testcases"]]
        calls.append(orders)
        return receipt(operation, orders, status=failure if len(calls) == 1 else None)

    monkeypatch.setattr(core_judge, "submit_snapshot", submit)
    tick(job)
    assert parent(job)["status"] in submissions.ACTIVE and parent(job)["score"] is None
    tick(job)
    assert parent(job)["status"] == failure
    assert parent(job)["score"] == (0 if failure == "compile_error" else None)


def test_lost_post_response_recovers_remote_job_instead_of_creating_another(suite, monkeypatch):
    job, spec = suite
    calls = []

    def submit(operation, snapshot, **kw):
        calls.append(operation)
        raise HTTPException(503)

    monkeypatch.setattr(core_judge, "submit_snapshot", submit)
    tick(job)
    first = rows(job)[0]
    assert first["attempted"] == 1 and first["status"] == "pending"
    assert parent(job)["status"] == "waiting" and parent(job)["run_id"] is None
    monkeypatch.setattr(core_judge, "get_run", lambda operation: receipt(operation, [1, 2]))
    tick(job)
    assert calls == [first["operation_id"]] and rows(job)[0]["status"] == "accepted"
    assert parent(job)["progress_current"] == 2


def test_retry_after_definite_absence_uses_same_id_and_snapshot(suite, monkeypatch):
    job, _ = suite
    snapshots = []

    def submit(operation, snapshot, **kw):
        snapshots.append((operation, snapshot.read()))
        if len(snapshots) == 1:
            raise HTTPException(503)
        return receipt(operation, [1, 2])

    monkeypatch.setattr(core_judge, "submit_snapshot", submit)
    monkeypatch.setattr(core_judge, "get_run", lambda operation: (_ for _ in ()).throw(HTTPException(404)))
    tick(job)
    tick(job)
    assert snapshots[0] == snapshots[1]


def test_no_elapsed_timeout_can_finalize_a_still_running_batch(suite, monkeypatch):
    job, _ = suite
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    with connect() as db:
        db.execute("UPDATE submissions SET created_at=?", (old,))
    monkeypatch.setattr(core_judge, "submit_snapshot", lambda op, snapshot, **kw: {
        "id": op, "status": "judging", "progress_current": 1, "progress_total": 2,
    })
    tick(job)
    assert parent(job)["status"] == "judging" and parent(job)["score"] is None
    monkeypatch.setattr(core_judge, "get_run", lambda op: receipt(op, [1, 2]))
    tick(job)
    assert parent(job)["status"] == "waiting" and parent(job)["progress_current"] == 2


def test_stale_lease_cannot_save_batch_receipt(suite):
    job, spec = suite
    leased = submissions.lease_job()
    planned = submissions.prepare_batches(leased, spec)
    with connect() as db:
        db.execute("UPDATE submissions SET lease_until=lease_until+1")
    submissions.save_batch(leased, spec, planned[0], receipt(planned[0]["operation_id"], [1, 2]))
    assert rows(job)[0]["status"] == "pending" and parent(job)["progress_current"] == 0


@pytest.mark.parametrize("result", [
    receipt("id", [1], status="accepted"),
    receipt("id", [1, 2], ["accepted", "wrong_answer"], status="accepted"),
    {**receipt("id", [1, 2]), "testcase_results": [{"index": 1, "status": "accepted"}] * 2},
])
def test_incomplete_or_contradictory_evidence_is_never_accepted(result):
    assert batches.normalize(result, [1, 2])["status"] == "system_error"


def test_public_eta_and_admin_actor_follow_the_actual_batch_operation(suite, monkeypatch):
    job, spec = suite
    monkeypatch.setattr(core_judge, "submit_snapshot", lambda op, snapshot, **kw: {
        "id": op, "status": "waiting", "progress_current": 0, "progress_total": 2,
    })
    tick(job)
    operation = rows(job)[0]["operation_id"]
    monkeypatch.setattr(settings, "core_admin_token", SecretStr("test-core-admin-token-" + "a" * 32))
    monkeypatch.setattr(judge_status, "snapshot", lambda: judge_status.QueueSnapshot(
        waiting_count=1, active_count=0, online_nodes=1, eligible_slots=1, free_slots=1,
        paused=False, competing_work=False, typical_job_seconds=5, waiting_positions={operation: 0},
    ))
    client = TestClient(app)
    response = client.get("/api/public/submissions")
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["estimated_start_seconds"] == 0
    assert "operation_id" not in response.text and job["account_id"] not in response.text
    response = client.post("/api/internal/core-admin/judge-actors", json={"job_ids": [operation]},
                           headers={"Authorization": "Bearer " + settings.core_admin_token.get_secret_value()})
    assert response.json()["data"]["submissions"][operation]["account_id"] == job["account_id"]


def test_existing_core_receipt_is_not_replanned(suite, monkeypatch):
    job, _ = suite
    with connect() as db:
        db.execute("UPDATE submissions SET run_id=?", (job["id"],))
    monkeypatch.setattr(batches, "plan", lambda *a: pytest.fail("migrated an in-flight legacy job"))
    monkeypatch.setattr(core_judge, "get_run", lambda operation: receipt(operation, [1, 2, 3, 4]))
    tick(job)
    assert parent(job)["status"] == "accepted" and not rows(job)


def test_old_release_lost_receipt_is_adopted_without_snapshot_conflict(suite, monkeypatch):
    job, _ = suite
    # Old ICPC snapshots may stop at their first wrong answer. They cannot be
    # reinterpreted as collect-all batches, even though run_id was never saved.
    monkeypatch.setattr(core_judge, "get_run", lambda operation: receipt(operation, [1], ["wrong_answer"]))
    monkeypatch.setattr(batches, "plan", lambda *a: pytest.fail("changed an existing operation"))
    tick(job)
    assert parent(job)["status"] == "wrong_answer" and parent(job)["run_id"] == job["id"]
    assert parent(job)["progress_current"] == 1 and not rows(job)


def test_upload_stream_boundary_uses_two_gib_policy(suite, monkeypatch):
    assert publications.MAX_PACKAGE == 2 * 1024**3
    monkeypatch.setattr(publications, "MAX_PACKAGE", 4)
    monkeypatch.setattr(publications, "publishing_account", lambda email: {"account_id": "author"})
    monkeypatch.setattr(publications, "prepare_request", lambda *a: {"status": "pending"})

    async def upload(content):
        async def receive():
            return {"type": "http.request", "body": content, "more_body": False}
        request = Request({"type": "http", "method": "POST", "path": "/", "headers": [(b"content-type", b"application/zip")]}, receive)
        return await publications.request_publication(request, "a" * 32, 1, ("author@example.test", hashlib.sha256(content).hexdigest()))

    assert asyncio.run(upload(b"1234"))["data"]["status"] == "pending"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(upload(b"12345"))
    assert exc.value.status_code == 413 and "2 GiB" in exc.value.detail


def test_snapshot_reuses_only_batch_files_and_resends_on_eviction(suite, monkeypatch):
    job, spec = suite
    ids = batches.batch_hashes(spec, [1, 2])
    missing = spec["testcases"][0]["input_sha"]
    calls = []

    def lookup(hashes, *, job_id):
        assert job_id
        assert hashes == ids
        return hashes - {missing}

    def submit(operation, snapshot, **kw):
        with zipfile.ZipFile(snapshot) as archive:
            files = set(archive.namelist())
            manifest = json.loads(archive.read("manifest.json"))
            assert manifest["operation_id"] == operation
            assert [case["index"] for case in manifest["testcases"]] == [1, 2]
            assert archive.read("blobs/" + manifest["source"]["sha256"]) == job["source_code"].encode()
        calls.append((operation, files, kw["actor_account_id"]))
        if kw.get("refs"):
            assert len(files) == 3 and "blobs/" + missing in files
            raise HTTPException(409, detail={"code": "artifact_missing"})
        assert {"blobs/" + sha for sha in ids} <= files
        return receipt(operation, [1, 2])

    monkeypatch.setattr(core_judge, "cached_hashes", lookup)
    monkeypatch.setattr(core_judge, "submit_snapshot", submit)
    tick(job)
    assert len(calls) == 2 and calls[0][0] == calls[1][0]
    assert calls[0][2] == calls[1][2] == job["account_id"]
    assert parent(job)["progress_current"] == 2


def summary(operation, status, failed=None, progress=0):
    return core_judge.normalize_run({
        "id": operation, "status": "completed",
        "progress_current": progress, "progress_total": 2,
        "result": {"final_status": status, "failed_testcase_order": failed,
                   "runtime_ms": 71, "memory_kb": 294912},
    }, operation, lambda: pytest.fail("already inline"))


@pytest.mark.parametrize("status", ["memory_limit_exceeded", "time_limit_exceeded", "runtime_error",
                                    "output_limit_exceeded", "wrong_answer", "compile_error", "system_error"])
def test_first_icpc_failure_skips_unsubmitted_batches(suite, monkeypatch, status):
    job, spec = suite
    failed = None if status in {"compile_error", "system_error"} else 1
    def submit(operation, snapshot, **kw):
        with zipfile.ZipFile(snapshot) as archive:
            assert json.loads(archive.read("manifest.json"))["collect_all_results"] is False
        return summary(operation, status, failed)
    monkeypatch.setattr(core_judge, "submit_snapshot", submit)
    tick(job)
    result = parent(job)
    assert result["status"] == status
    assert result["progress_current"] == (1 if failed else 0)
    assert result["progress_total"] == 4
    assert rows(job)[1]["attempted"] == 0 and rows(job)[1]["status"] == "skipped"
    assert not submissions.process_one()


def test_summary_in_later_batch_uses_original_case_order(suite, monkeypatch):
    job, spec = suite
    def submit(operation, snapshot, **kw):
        with zipfile.ZipFile(snapshot) as archive:
            first = json.loads(archive.read("manifest.json"))["testcases"][0]["index"]
        if first == 1:
            return summary(operation, "accepted", progress=2)
        return summary(operation, "memory_limit_exceeded", first)
    monkeypatch.setattr(core_judge, "submit_snapshot", submit)
    tick(job)
    tick(job)
    assert parent(job)["status"] == "memory_limit_exceeded"
    assert parent(job)["memory_kb"] == 294912
    assert parent(job)["progress_current"] == 3


def test_summary_cannot_bypass_evidence_checks():
    failure = summary("id", "wrong_answer", 1)
    assert batches.normalize(failure, [1, 2], scored=True)["status"] == "system_error"
    invalid = [summary("id", "accepted", progress=1), summary("id", "accepted", 2, 2),
               summary("id", "wrong_answer", 3), summary("id", "wrong_answer"),
               {**failure, "testcase_results": [{"index": 1, "status": "wrong_answer"}]}]
    for result in invalid:
        assert batches.normalize(result, [1, 2], scored=False)["status"] == "system_error"


def test_runtime_error_stores_only_safe_reason(suite, monkeypatch):
    job, _ = suite
    def submit(operation, snapshot, **kw):
        return core_judge.normalize_run({
            "id": operation, "status": "completed", "progress_current": 1, "progress_total": 2,
            "result": {"final_status": "runtime_error", "failed_testcase_order": 1,
                       "judge_message": "Traceback:\n  /private/path\nIndexError: secret input"},
        }, operation, lambda: pytest.fail("already inline"))
    monkeypatch.setattr(core_judge, "submit_snapshot", submit)
    tick(job)
    assert parent(job)["message"] == "IndexError"
    assert "secret" not in rows(job)[0]["result"]
    monkeypatch.setattr(judge_status, "snapshot", lambda: None)
    client = TestClient(app)
    for url in ["/api/public/submissions", "/api/problems/1/submissions?scope=all"]:
        response = client.get(url)
        assert response.status_code == 200, response.text
        item = response.json()["items"][0]
        assert item["runtime_reason"] == "IndexError"
        assert "message" not in item and "secret" not in response.text
    with connect() as db:
        db.execute("UPDATE submissions SET message='IndexError: secret' WHERE id=?", (job["id"],))
    assert client.get("/api/public/submissions").json()["items"][0]["runtime_reason"] is None


def test_ioi_reason_belongs_to_the_first_failure_only():
    spec = {"testcases": [{"index": 1}, {"index": 2}], "subtasks": [{"points": 100, "testcase_orders": [1, 2]}]}
    def batch(index, code):
        run = dict(receipt(str(index), [index], ["runtime_error"]), failed_testcase_order=index, runtime_reason=code)
        return {"status": "runtime_error", "result": json.dumps(run)}
    assert batches.aggregate(spec, [batch(2, "KeyError"), batch(1, "IndexError")])["message"] == "IndexError"
    assert batches.aggregate(spec, [batch(1, None), batch(2, "KeyError")])["message"] is None
