from fastapi.testclient import TestClient

from problems_service import judge_status, submissions
from problems_service.config import settings
from problems_service.db import connect, init_db, now
from problems_service.main import app


def queue(**changes):
    return judge_status.QueueSnapshot(**{
        "waiting_count": 0, "active_count": 0, "online_nodes": 2, "eligible_slots": 2, "free_slots": 2,
        "paused": False, "competing_work": False, "typical_job_seconds": 8, "waiting_positions": {},
        **changes,
    })


def test_advisory_estimates_require_credible_capacity_and_samples():
    assert judge_status.estimate(queue(), 0) == (0, "ready")
    assert judge_status.estimate(queue(), 3) == (8, "estimated")
    assert judge_status.estimate(queue(waiting_count=5, active_count=2, free_slots=0), 4) == (24, "estimated")
    assert judge_status.estimate(queue(waiting_count=1, active_count=0, free_slots=0), 1) == (None, "insufficient_data")
    assert judge_status.estimate(queue(typical_job_seconds=None, active_count=2, free_slots=0), 3) == (None, "insufficient_data")
    assert judge_status.estimate(queue(competing_work=True), 0) == (None, "insufficient_data")
    assert judge_status.estimate(queue(competing_work=True, uncontested_free_slots=1), 0) == (0, "ready")
    shared = queue(competing_work=True, uncontested_free_slots=0, shared_delay_seconds=12,
                   typical_job_seconds=None, free_slots=0)
    assert judge_status.estimate(shared, 0) == (12, "estimated")
    assert judge_status.estimate(shared, 2) == (None, "insufficient_data")
    assert judge_status.estimate(shared.model_copy(update={"typical_job_seconds": 8}), 2) == (20, "estimated")
    assert judge_status.estimate(queue(paused=True), 0) == (None, "paused")
    assert judge_status.estimate(queue(online_nodes=0, eligible_slots=0, free_slots=0), 0) == (None, "offline")
    assert judge_status.estimate(None, 0) == (None, "offline")


def test_public_handle_migration_keeps_existing_submissions(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    init_db()
    with connect() as db:
        db.execute("DROP INDEX submission_public_handle")
        db.execute("ALTER TABLE submissions DROP COLUMN author_handle")
        db.execute("""
            INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,
                                     title,document,judge_spec,status,requested_at)
            VALUES(1,'editor','id',1,'digest','account','handle','Problem','{}','{}','approved',?)
        """, (now(),))
        db.execute("""
            INSERT INTO submissions(id,problem_id,account_id,language,source_code,created_at,updated_at)
            VALUES('old',1,'private','cpp17','source',?,?)
        """, (now(), now()))
    init_db()
    with connect() as db:
        row = db.execute("SELECT id,author_handle FROM submissions WHERE id='old'").fetchone()
        assert tuple(row) == ("old", None)


def test_status_feed_filters_public_rows_and_hides_private_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    init_db()
    stamp = now()
    queued = "a" * 32
    staged = "b" * 32
    finished = "c" * 32

    async def no_dispatch(stop):
        await stop.wait()

    monkeypatch.setattr(submissions, "dispatch", no_dispatch)
    telemetry = queue(waiting_count=1, active_count=2, free_slots=0, waiting_positions={queued: 0})
    monkeypatch.setattr(judge_status, "snapshot", lambda: telemetry)
    with connect() as db:
        for index, state in enumerate(("approved", "rejected"), start=1):
            db.execute("""
                INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,
                                         author_name,title,document,judge_spec,status,requested_at)
                VALUES (?,'editor',?,1,?,'private-id','author',?,'{}','{}',?,?)
            """, (index, f"p{index}", f"digest{index}", f"Problem {index}", state, stamp))
        db.executemany("""
            INSERT INTO submissions(id,problem_id,account_id,author_handle,language,source_code,run_id,status,
                                    created_at,updated_at,progress_current,progress_total,message,runtime_ms,memory_kb)
            VALUES (?,?, 'personal-id', ?,?,'private source',?,?,?, ?,0,10,'private compiler message',?,?)
        """, [
            (queued, 1, "test_user", "cpp17", queued, "waiting", stamp, stamp, None, None),
            (staged, 1, None, "java8", None, "waiting", stamp, stamp, None, None),
            (finished, 1, "test_user", "python311", finished, "accepted", stamp, stamp, 40, 1234),
            ("d" * 32, 2, "test_user", "cpp17", None, "accepted", stamp, stamp, None, None),
        ])
    with TestClient(app) as browser:
        path = "/api/public/submissions"
        response = browser.get(path)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        payload = response.json()
        assert payload["total"] == 3
        by_id = {item["id"]: item for item in payload["items"]}
        assert by_id[queued]["estimated_start_seconds"] == 8
        assert by_id[staged]["estimated_start_seconds"] is None
        assert by_id[finished]["estimated_start_seconds"] is None
        assert by_id[finished]["runtime_ms"] == 40 and by_id[finished]["memory_kb"] == 1234
        for item in by_id.values():
            assert item["problem_id"] == "1"
            assert {"account_id", "display_name", "email", "source_code", "message", "run_id", "lease_until"}.isdisjoint(item)
        assert "private" not in response.text
        filters = {"handle": "TEST_USER", "language": "python311", "status": "accepted", "problem_id": 1}
        assert [row["id"] for row in browser.get(path, params=filters).json()["items"]] == [finished]
        assert len(browser.get(path, params={"limit": 1, "offset": 1}).json()["items"]) == 1
        assert browser.get(path, params={"submission_id": queued.upper()}).json()["total"] == 1
        assert browser.get(path, params={"status": "invented"}).status_code == 422
        assert browser.get(path, params={"language": "invented"}).status_code == 422
        assert browser.get(f"/api/submissions/{queued}").status_code == 401
