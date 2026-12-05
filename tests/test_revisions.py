import hashlib
import json
import sqlite3
from io import BytesIO
from uuid import uuid4
import zipfile

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from problems_service import core_judge, judge_batches, publications, revisions, submissions
from problems_service.auth import ProblemsUser
from problems_service.config import settings
from problems_service.db import SCHEMA, connect, init_db, now
from problems_service.main import app


def package(tmp_path, label, *, count=2):
    document = {"title": label, "statement": f"{label} ![](asset://asset-1)", "default_language": "ko",
                "translations": {}, "time_limit_ms": 1000, "memory_limit_mb": 64,
                "languages": ["python311"], "assets": {"asset-1": {"path": "image.png", "mime_type": "image/png"}}}
    spec = {"testcases": [], "resources": [], "subtasks": [{"points": 100, "testcase_orders": list(range(1, count+1))}],
            "language_resource_limits": {}}
    target = BytesIO()
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("image.png", label.encode())
        for index in range(1, count+1):
            case = {"index": index}
            for field, key in (("input", "input_sha"), ("output", "answer_sha")):
                content = (label + str(index) + field).encode()
                path = f"{index}.{field}"
                archive.writestr(path, content)
                case[field], case[key] = path, hashlib.sha256(content).hexdigest()
            spec["testcases"].append(case)
        checker = b"checker"
        archive.writestr("checker.cpp", checker)
        spec["resources"] = [{"name": "checker.cpp", "role": "checker", "path": "checker.cpp", "sha256": hashlib.sha256(checker).hexdigest()}]
    digest = hashlib.sha256(target.getvalue()).hexdigest()
    publications.archive_path(digest).write_bytes(target.getvalue())
    return digest, {"document": document, "judge": spec}


@pytest.fixture
def problem(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "core_judge_token", SecretStr("a"*40))
    monkeypatch.setattr(settings, "editor_secret", SecretStr("b"*40))
    monkeypatch.setattr(core_judge, "enabled", lambda: True)
    monkeypatch.setattr(core_judge, "get_run", lambda operation: (_ for _ in ()).throw(HTTPException(404)))
    init_db()
    digest, validated = package(tmp_path, "Original")
    with connect() as db:
        db.execute("""INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,
                    title,document,judge_spec,status,requested_at) VALUES(1,'contest','contest/problem',7,?,'original-author',
                    '2026 Contest','Original',?,?,'approved',?)""",
                   (digest, json.dumps(validated["document"]), json.dumps(validated["judge"]), now()))
    return digest, validated, tmp_path


def submit():
    with connect() as db:
        return submissions.submit(1, submissions.Source(language="python311", source_code="print(1)"), db,
                                  ProblemsUser(account_id=str(uuid4()), handle="member"))


def change_statement(**changes):
    with connect() as db:
        return revisions.update_statement(db, 1, expected_revision=1, changes=changes, actor="manager", reason="오타 수정")


def test_public_id_original_provenance_and_old_revision_survive_edits(problem):
    original, validated, _ = problem
    with connect() as db:
        first = revisions.ensure_current_revision(db, 1)
    changed = change_statement(title="Corrected", statement="Corrected statement")
    assert changed["number"] == 2 and changed["id"] != first["id"]
    assert changed["digest"] == changed["asset_digest"] == original
    assert changed["document_digest"] != first["document_digest"]
    with connect() as db:
        current = dict(db.execute("SELECT * FROM publications WHERE id=1").fetchone())
        assert current["title"] == "Corrected" and current["id"] == 1
        assert current["source_id"] == "contest/problem" and current["source_revision"] == 7
        saved = dict(db.execute("SELECT * FROM problem_revisions WHERE id=?", (first["id"],)).fetchone())
        assert saved == first and json.loads(saved["document"]) == validated["document"]
        assert json.loads(changed["source"]) == {"kind": "contest", "id": "contest/problem", "revision": 7}
        audit = dict(db.execute("SELECT * FROM problem_revision_audit").fetchone())
        assert (audit["actor"], audit["reason"], audit["previous_revision_id"]) == ("manager", "오타 수정", first["id"])
        for sql in ("UPDATE problem_revisions SET title='corrupted' WHERE id=?", "DELETE FROM problem_revisions WHERE id=?"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                db.execute(sql, (first["id"],))


def test_compare_and_swap_reason_and_content_scope_are_enforced(problem):
    change_statement(statement="New")
    with connect() as db:
        with pytest.raises(HTTPException) as error:
            revisions.update_statement(db, 1, expected_revision=1, changes={"statement": "Stale"}, actor="m", reason="reason")
        assert error.value.status_code == 409
    with connect() as db:
        assert db.execute("SELECT count(*) FROM problem_revisions").fetchone()[0] == 2
    for changes, reason in (({"time_limit_ms": 100}, "Reason"), ({"assets": {}}, "Reason"), ({"statement": "x"}, " ")):
        with connect() as db, pytest.raises(HTTPException) as error:
            revisions.update_statement(db, 1, expected_revision=2, changes=changes, actor="m", reason=reason)
        assert error.value.status_code == 422
    with pytest.raises(HTTPException) as invalid:
        change_statement(statement="asset://asset-999")
    assert invalid.value.status_code == 409  # The expected version still wins CAS.
    with connect() as db, pytest.raises(HTTPException) as invalid:
        revisions.update_statement(db, 1, expected_revision=2, changes={"statement":"asset://asset-999"},actor="m",reason="r")
    assert invalid.value.status_code==422


def test_submit_reads_and_validates_under_the_writer_transaction(problem, monkeypatch):
    original_find = submissions.find_problem
    def locked(db, *args, **kwargs):
        assert db.in_transaction
        return original_find(db, *args, **kwargs)
    monkeypatch.setattr(submissions, "find_problem", locked)
    result = submit()
    assert "problem_revision_id" not in result and result["problem_revision"] == 1
    revision = change_statement(statement="Updated after submission")
    with connect() as db:
        job = dict(db.execute("SELECT * FROM submissions WHERE id=?", (result["id"],)).fetchone())
        assert job["problem_revision_id"] is not None
        assert job["problem_revision_id"] != revision["id"]
    leased = submissions.lease_job()
    assert leased["problem_revision"] == 1 and "Original" in leased["document"]
    with BytesIO() as snapshot:
        judge_batches.write_snapshot(snapshot, leased, json.loads(leased["judge_spec"]))
        assert json.loads(zipfile.ZipFile(snapshot).read("manifest.json"))["context_hash"] == problem[0]


def test_legacy_null_submissions_are_pinned_before_an_admin_changes_anything(problem):
    with connect() as db:
        db.execute("""INSERT INTO submissions(id,problem_id,account_id,language,source_code,created_at,updated_at,run_id)
                      VALUES('legacy',1,'member','python311','print(1)',?,?, 'old-remote')""", (now(), now()))
    change_statement(statement="New statement")
    with connect() as db:
        row = db.execute("SELECT revision.number,submissions.run_id FROM submissions JOIN problem_revisions AS revision ON revision.id=submissions.problem_revision_id WHERE submissions.id='legacy'").fetchone()
        assert tuple(row) == (1, "old-remote")


def test_package_replacement_preserves_pinned_case_plan_and_scoring(problem, monkeypatch):
    result = submit()
    leased = submissions.lease_job()
    old_spec = json.loads(leased["judge_spec"])
    old_plan = submissions.prepare_batches(leased, old_spec)
    with connect() as db:
        db.execute("UPDATE submissions SET lease_until=0,next_attempt_at=0")
    digest, validated = package(problem[2], "Replacement", count=1)
    with connect() as db:
        revision = revisions.replace_validated_package(db, 1, expected_revision=1, validated=validated,
                    digest=digest, actor="manager", reason="테스트 보완", source={"editor_problem_id": "a"*32})
    fresh = submissions.lease_job()
    assert fresh["digest"] == problem[0] and fresh["problem_revision"] == 1
    assert json.loads(fresh["judge_spec"]) == old_spec
    assert submissions.prepare_batches(fresh, old_spec)[0]["operation_id"] == old_plan[0]["operation_id"]
    run = {"status": "accepted", "progress_current": 2, "progress_total": 2,
           "testcase_results": [{"index": 1, "status": "accepted"}, {"index": 2, "status": "accepted"}]}
    submissions.save_batch(fresh, old_spec, old_plan[0], run)
    with connect() as db:
        final = dict(db.execute("SELECT * FROM submissions WHERE id=?", (result["id"],)).fetchone())
        assert final["status"] == "accepted" and final["score"] == 100 and final["progress_total"] == 2
        assert revision["number"] == 2 and revision["digest"] == digest


def test_old_and_new_revision_images_and_judge_only_replacement_are_independent(problem):
    with connect() as db:
        first = revisions.ensure_current_revision(db, 1)
    original_client = TestClient(app)
    url1 = original_client.get("/api/problems/1").json()["description"]
    assert "/revisions/1/assets/asset-1" in url1
    digest, validated = package(problem[2], "New image")
    with connect() as db:
        revisions.replace_validated_package(db, 1, expected_revision=1, validated=validated, digest=digest,
                    actor="manager", reason="채점만 교체", preserve_statement=True)
    assert original_client.get("/api/problems/1/revisions/2/assets/asset-1").content == b"Original"
    assert original_client.get("/api/problems/1/revisions/1/assets/asset-1").content == b"Original"
    legacy = original_client.get("/api/problems/1/assets/asset-1")
    assert legacy.content == b"Original" and "immutable" not in legacy.headers["cache-control"]
    with connect() as db:
        revisions.replace_validated_package(db, 1, expected_revision=2, validated=validated, digest=digest,
                    actor="manager", reason="지문도 교체")
    latest = original_client.get("/api/problems/1/revisions/3/assets/asset-1")
    assert latest.content == b"New image" and "immutable" in latest.headers["cache-control"]
    assert original_client.get("/api/problems/1/revisions/1/assets/asset-1").content == b"Original"
    assert first["asset_digest"] == problem[0]


def test_init_backfills_all_legacy_rows_and_preserves_current_batches(problem):
    result = submit()
    leased = submissions.lease_job()
    planned = submissions.prepare_batches(leased, json.loads(leased["judge_spec"]))
    before = dict(planned[0])
    # Simulate an old writer that did not yet persist the pinned revision.
    with connect() as db:
        db.execute("UPDATE submissions SET problem_revision_id=NULL,run_id=?", (result["id"],))
    init_db()
    init_db()
    with connect() as db:
        row = db.execute("SELECT problem_revision_id,run_id FROM submissions").fetchone()
        assert row["problem_revision_id"] is not None and row["run_id"] == result["id"]
        assert submissions.batch_rows(db, result["id"])[0] == before
        assert db.execute("SELECT count(*) FROM problem_revisions").fetchone()[0] == 2


def test_review_initializes_the_first_revision_for_legacy_cli_insert(problem):
    with connect() as db:
        db.execute("UPDATE publications SET status='pending'")
        publications.review_decision(1, publications.Decision(decision="approve"), db,
                                    ProblemsUser(account_id="manager", is_service_master=True))
    with connect() as db:
        assert db.execute("SELECT revision_number FROM publications WHERE id=1").fetchone()[0] == 1


def test_real_pre_revision_schema_migrates_without_reassigning_pending_batches(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    legacy = SCHEMA.split("CREATE TABLE IF NOT EXISTS problem_revisions")[0]
    for field in ("    current_revision_id INTEGER REFERENCES problem_revisions(id),\n",
                  "    revision_number INTEGER,\n", "    revision_created_at TEXT,\n",
                  "    execution_id TEXT,\n", "    execution_started_at TEXT,\n", "    execution_actor_id TEXT,\n"):
        legacy = legacy.replace(field, "")
    legacy = legacy.replace("    message TEXT,\n    problem_revision_id INTEGER REFERENCES problem_revisions(id)", "    message TEXT")
    db = sqlite3.connect(tmp_path / "problems.sqlite3")
    db.executescript(legacy)
    db.execute("""INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,title,
                  document,judge_spec,status,requested_at) VALUES(31,'contest','legacy',7,'digest','author','author','Original','{}','{}','approved',?)""", (now(),))
    db.execute("""INSERT INTO submissions(id,problem_id,account_id,language,source_code,created_at,updated_at,run_id)
                  VALUES('old',31,'member','cpp17','source',?,?,'remote')""", (now(), now()))
    db.execute("""INSERT INTO submission_batch_runs(submission_id,batch_index,operation_id,case_orders,status,attempted)
                  VALUES('old',0,'operation','[1,2]','judging',1)""")
    db.commit()
    db.close()
    init_db()
    init_db()
    with connect() as db:
        row = db.execute("SELECT problem_revision_id,run_id FROM submissions WHERE id='old'").fetchone()
        assert row["problem_revision_id"] is not None and row["run_id"] == "remote"
        assert db.execute("SELECT number FROM problem_revisions WHERE id=?", (row["problem_revision_id"],)).fetchone()[0] == 1
        assert db.execute("SELECT status,attempted,operation_id FROM submission_batch_runs").fetchone()[:] == ("judging",1,"operation")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cross_problem_submission_revision_is_rejected(problem):
    result = submit()
    with connect() as db:
        db.execute("""INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,title,
                    document,judge_spec,status,requested_at) VALUES(2,'editor','other',1,'other','a','a','Other','{}','{}','approved',?)""", (now(),))
        other = revisions.ensure_current_revision(db, 2)
        with pytest.raises(sqlite3.IntegrityError, match="another problem"):
            db.execute("UPDATE submissions SET problem_revision_id=? WHERE id=?", (other["id"], result["id"]))
