from fastapi.testclient import TestClient

from problems_service import auth, judge_status, submissions
from problems_service.config import settings
from problems_service.db import connect, init_db, now
from problems_service.main import app
from test_revisions import problem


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
        assert all(item["difficulty"] is None for item in payload["items"])
        with connect() as db:
            db.execute("""UPDATE publications SET document = json_set(document, '$.difficulty', '골드 IV',
                          '$.private_notes', 'not-for-feed') WHERE id = 1""")
        rated = browser.get(path)
        assert {item["difficulty"] for item in rated.json()["items"]} == {"골드 IV"}
        assert "not-for-feed" not in rated.text
        assert all("difficulty_provisional" not in item for item in rated.json()["items"])
        with connect() as db:
            db.execute("""UPDATE publications SET document=json_set(document,
                          '$.difficulty_provisional', json('true')) WHERE id=1""")
        provisional = browser.get(path).json()["items"]
        assert all(item["difficulty_provisional"] is True and item["difficulty"] == "골드 IV"
                   for item in provisional)
        with connect() as db:
            db.execute("""UPDATE publications SET document = json_set(document, '$.difficulty', 'invalid') WHERE id = 1""")
        assert all(item["difficulty"] is None and "difficulty_provisional" not in item
                   for item in browser.get(path).json()["items"])
        by_id = {item["id"]: item for item in payload["items"]}
        assert by_id[queued]["estimated_start_seconds"] == 8
        # Undispatched local work follows the Core queue instead of losing its
        # estimate simply because no Core operation ID has been assigned yet.
        assert by_id[staged]["estimated_start_seconds"] == 8
        assert by_id[staged]["estimate_reason"] == "estimated"
        assert by_id[finished]["estimated_start_seconds"] is None
        assert by_id[finished]["runtime_ms"] == 40 and by_id[finished]["memory_kb"] == 1234
        for item in by_id.values():
            assert item["problem_id"] == "1"
            assert {"account_id", "display_name", "email", "source_code", "message", "run_id", "lease_until",
                    "execution_id", "execution_actor_id", "problem_revision_id", "progress_current", "progress_total"}.isdisjoint(item)
            assert "execution_started_at" in item
        assert "private" not in response.text
        filters = {"handle": "TEST_USER", "language": "python311", "status": "accepted", "problem_id": 1}
        assert [row["id"] for row in browser.get(path, params=filters).json()["items"]] == [finished]
        assert len(browser.get(path, params={"limit": 1, "offset": 1}).json()["items"]) == 1
        assert browser.get(path, params={"submission_id": queued.upper()}).json()["total"] == 1
        assert browser.get(path, params={"status": "invented"}).status_code == 422
        assert browser.get(path, params={"language": "invented"}).status_code == 422
        assert browser.get(f"/api/submissions/{queued}").status_code == 401


def test_all_participant_submission_responses_hide_case_progress_and_internal_receipts(problem, monkeypatch):
    import json
    from uuid import uuid4

    viewer = auth.ProblemsUser(account_id=str(uuid4()),handle="member")
    monkeypatch.setitem(app.dependency_overrides,auth.require_problems_user,lambda:viewer)
    monkeypatch.setattr(judge_status,"snapshot",lambda:None)
    browser=TestClient(app)
    created=browser.post("/api/problems/1/submissions",json={"language":"python311","source_code":"print(1)"})
    assert created.status_code==202,created.text
    submission=created.json()
    identifier=submission["id"]
    assert submission["status"]=="waiting" and submission["execution_started_at"] is None
    assert submission["source_code"]=="print(1)"

    stamp=now()
    with connect() as db:
        # Simulate future worker columns as well as today's private fields.
        # A new internal column must never become a public API by default.
        db.execute("ALTER TABLE submissions ADD COLUMN testcase_results TEXT")
        db.execute("ALTER TABLE submissions ADD COLUMN progress_percent REAL")
        db.execute("""UPDATE submissions SET status='judging',progress_current=1,progress_total=2,
                    progress_percent=50,testcase_results=?,execution_started_at=?,runtime_ms=77,memory_kb=88,score=99,
                    execution_id=?,execution_actor_id='private-manager-id' WHERE id=?""",
                   (json.dumps({"private-marker":"secret-test-input"}),stamp,uuid4().hex,identifier))
        revision=db.execute("SELECT problem_revision_id FROM submissions WHERE id=?", (identifier,)).fetchone()[0]
        request_id=uuid4().hex
        db.execute("INSERT INTO rejudge_requests VALUES(?,1,?,'private-manager-id','private reason','completed',?,?)",
                   (request_id,revision,stamp,stamp))
        historical={"status":"accepted","progress_current":2,"progress_total":2,"progress_percent":100,
                    "runtime_ms":4,"memory_kb":12,"score":100,"created_at":stamp,"updated_at":stamp,
                    "execution_started_at":stamp,"run_id":"private-run-id","execution_actor_id":"private-manager-id",
                    "testcase_results":[{"index":1,"input":"secret-test-input"}],"batches":[{"case_orders":[1,2]}],
                    "snapshot":{"private-marker":"secret-test-input"}}
        db.execute("""INSERT INTO submission_attempts(submission_id,execution_id,actor_id,problem_revision_id,receipt,archived_at,rejudge_request_id)
                      VALUES(?,?,?,?,?,?,?)""",
                   (identifier,uuid4().hex,viewer.account_id,revision,json.dumps(historical),stamp,request_id))

    detail=browser.get("/api/submissions/"+identifier)
    own=browser.get("/api/submissions")
    public=browser.get("/api/public/submissions")
    for response in (created,detail,own,public):
        assert response.status_code in {200,202},response.text
        def assert_projection(value):
            if isinstance(value,dict):
                assert {"progress_current","progress_total","progress_percent","testcase_results","batches","snapshot",
                        "problem_revision_id","account_id","execution_id","execution_actor_id","run_id","core_operation_id"}.isdisjoint(value)
                for item in value.values():
                    assert_projection(item)
            elif isinstance(value,list):
                for item in value:
                    assert_projection(item)
        assert_projection(response.json())
        assert "secret-test-input" not in response.text
        assert "private-manager-id" not in response.text
    for item in (detail.json(),own.json()["items"][0],public.json()["items"][0]):
        assert item["status"]=="judging" and item["execution_started_at"]==stamp
        assert all(item[key] is None for key in ("runtime_ms","memory_kb","score"))
    assert detail.json()["previous_results"][0]["score"]==100
    assert detail.json()["previous_results"][0]["execution_started_at"]==stamp
    assert "source_code" not in own.json()["items"][0] and "source_code" not in public.json()["items"][0]

    with connect() as db:
        assert tuple(db.execute("SELECT progress_current,progress_total FROM submissions WHERE id=?",(identifier,)).fetchone())==(1,2)
        assert json.loads(db.execute("SELECT receipt FROM submission_attempts").fetchone()[0])["progress_total"]==2
        db.execute("UPDATE submissions SET status='accepted',runtime_ms=7,memory_kb=19,score=100,updated_at=? WHERE id=?",(stamp,identifier))
    finished=browser.get("/api/submissions/"+identifier).json()
    assert (finished["runtime_ms"],finished["memory_kb"],finished["score"])==(7,19,100)

    monkeypatch.setitem(app.dependency_overrides,auth.require_problems_user,
                        lambda:auth.ProblemsUser(account_id=str(uuid4()),handle="someone_else"))
    assert browser.get("/api/submissions/"+identifier).status_code==403
    assert browser.get("/api/submissions").json()=={"items":[],"total":0}
