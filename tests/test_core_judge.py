from problems_service.judge_catalog import CATALOG_ID, CATALOG_DIGEST
import hashlib
import json
import time
import zipfile
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from pydantic import AnyHttpUrl, SecretStr, ValidationError

from problems_service import core_judge, publications, submissions, upstream
from problems_service.config import Config, settings
from problems_service.db import connect, init_db, now


CORE = "https://judge.example.test/api"
TOKEN = "isolated-problems-judge-token-" + "a" * 8


def test_private_judge_uses_configured_ca_without_disabling_verification(monkeypatch, tmp_path):
    ca = tmp_path / "judge-ca.crt"
    ca.write_text("test public CA")
    monkeypatch.setattr(settings, "core_judge_api_url", AnyHttpUrl("https://10.10.10.101:6443/api"))
    monkeypatch.setattr(settings, "core_judge_token", SecretStr(TOKEN))
    monkeypatch.setattr(settings, "core_judge_ca_file", ca)
    context = object()
    monkeypatch.setattr(core_judge.ssl, "create_default_context", lambda *, cafile: context if cafile == str(ca) else pytest.fail("wrong CA"))

    def request(method, url, **kwargs):
        assert kwargs["verify"] is context
        assert url == "https://10.10.10.101:6443/api/judge/v1/problems/queue-status"
        return httpx.Response(200, json={"data": {"waiting_count": 0}})

    monkeypatch.setattr(core_judge.httpx, "request", request)
    assert core_judge.request("/queue-status") == {"waiting_count": 0}


def test_unreadable_private_ca_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "core_judge_api_url", AnyHttpUrl(CORE))
    monkeypatch.setattr(settings, "core_judge_token", SecretStr(TOKEN))
    monkeypatch.setattr(settings, "core_judge_ca_file", tmp_path / "missing.crt")
    monkeypatch.setattr(core_judge.httpx, "request", lambda *args, **kwargs: pytest.fail("unverified request"))
    with pytest.raises(HTTPException) as error:
        core_judge.request("/queue-status")
    assert error.value.status_code == 503


@pytest.fixture
def configured(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "core_judge_api_url", AnyHttpUrl(CORE))
    monkeypatch.setattr(settings, "core_judge_token", SecretStr(TOKEN))
    init_db()


def test_core_snapshot_retries_and_finishes_a_submission_without_contest(configured, monkeypatch):
    submission_id = uuid4().hex
    requester = str(uuid4())
    digest = hashlib.sha256(b"fixture archive").hexdigest()
    input_text, output_text = b"3 5\n", b"8\n"
    spec = {
        "testcases": [
            {"index": 1, "input": "data/1.in", "output": "data/1.out",
             "input_sha": hashlib.sha256(input_text).hexdigest(),
             "answer_sha": hashlib.sha256(output_text).hexdigest()},
        ],
        "resources": [], "language_resource_limits": {},
        "subtasks": [{"points": 100, "testcase_orders": [1]}],
    }
    document = {"title": "Fixture", "time_limit_ms": 1000, "memory_limit_mb": 64, "languages": ["python311"]}
    with zipfile.ZipFile(publications.archive_path(digest), "w") as archive:
        archive.writestr("data/1.in", input_text)
        archive.writestr("data/1.out", output_text)

    with connect() as db:
        db.execute(
            """INSERT INTO publications(source_kind, source_id, source_revision, digest,
                author_id, author_name, title, document, judge_spec, status, requested_at)
            VALUES ('editor','fixture',1,?,'author','writer','Fixture',?,?,'approved',?)""",
            (digest, json.dumps(document), json.dumps(spec), now()),
        )
        db.execute(
            """INSERT INTO submissions(id, problem_id, account_id, language, source_code,
                created_at, updated_at, progress_total) VALUES (?,1,?,'python311','print(8)',?,?,1)""",
            (submission_id, requester, now(), now()),
        )

    def no_contest(*args, **kwargs):
        pytest.fail("Common mode contacted Contest")

    monkeypatch.setattr(upstream, "request", no_contest)
    snapshots = []
    requests = []

    def mock_request(method, url, *, headers, **kwargs):
        requests.append((method, url))
        assert headers["Authorization"] == "Bearer " + TOKEN
        assert not kwargs["follow_redirects"]
        job = {"id": submission_id, "progress_current": 0, "progress_total": 1}
        if url.endswith("/artifacts/lookup"):
            assert headers["X-ZOJ-Judge-Job-Id"]
            assert method == "POST" and "X-ZOJ-Actor-Account-Id" not in headers
            assert sorted(kwargs["json"]["hashes"]) == sorted([spec["testcases"][0][field] for field in ("input_sha", "answer_sha")])
            return httpx.Response(200, json={"data": {"present": [], "snapshot_refs": True}})
        if method == "POST":
            assert headers["Content-Type"] == "application/zip"
            assert headers["X-ZOJ-Actor-Account-Id"] == requester
            assert headers["X-ZOJ-Problem-Number"] == "1"
            assert headers["X-ZOJ-Problem-Title"] == "Rml4dHVyZQ=="
            snapshots.append(b"".join(kwargs["content"]))
            manifest = json.loads(zipfile.ZipFile(BytesIO(snapshots[-1])).read("manifest.json"))
            assert manifest["operation_id"] == submission_id and manifest["collect_all_results"]
            assert requester not in repr(manifest)
            if len(snapshots) == 1:
                return httpx.Response(503)
            return httpx.Response(202, json={"data": {
                **job, "status": "waiting", "progress_current": None, "progress_total": None,
            }})
        assert "X-ZOJ-Actor-Account-Id" not in headers
        if len(snapshots) <= 1:
            # Ambiguous POST responses are looked up before the deterministic
            # snapshot is resent; only a definite 404 permits that resend.
            return httpx.Response(404)
        if url.endswith("/result"):
            return httpx.Response(200, json={"result": {
                "final_status": "accepted", "testcase_results": [{"index": 1, "final_status": "accepted"}],
                "runtime_ms": 8, "memory_kb": 17,
            }})
        return httpx.Response(200, json={"data": {
            **job, "status": "completed", "progress_current": 1, "result_available": True, "result": None,
        }})

    monkeypatch.setattr(core_judge.httpx, "request", mock_request)

    def queued():
        with connect() as db:
            return dict(db.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone())

    def due_now():
        with connect() as db:
            db.execute("UPDATE submissions SET next_attempt_at=0 WHERE id=?", (submission_id,))

    assert submissions.process_one()
    assert queued()["status"] == "waiting"
    assert queued()["run_id"] is None
    assert queued()["next_attempt_at"] > time.time()
    due_now()
    assert submissions.process_one()
    assert queued()["run_id"] == submission_id
    assert queued()["progress_current"] == 0
    assert queued()["progress_total"] == 1
    assert snapshots[0] == snapshots[1]
    due_now()
    assert submissions.process_one()
    finished = queued()
    assert finished["status"] == "accepted"
    assert finished["score"] == 100
    assert (finished["progress_current"], finished["runtime_ms"], finished["memory_kb"]) == (1, 8, 17)
    assert requests == [
        ("GET", f"{CORE}/judge/v1/problems/jobs/{submission_id}"),
        ("POST", f"{CORE}/judge/v1/problems/artifacts/lookup"),
        ("POST", f"{CORE}/judge/v1/problems/snapshots/{submission_id}"),
        ("GET", f"{CORE}/judge/v1/problems/jobs/{submission_id}"),
        ("POST", f"{CORE}/judge/v1/problems/artifacts/lookup"),
        ("POST", f"{CORE}/judge/v1/problems/snapshots/{submission_id}"),
        ("GET", f"{CORE}/judge/v1/problems/jobs/{submission_id}"),
        ("GET", f"{CORE}/judge/v1/problems/jobs/{submission_id}/result"),
    ]


def test_legacy_run_receipt_still_polls_original_backend(configured, monkeypatch):
    run_id = str(uuid4())

    def legacy(path, params):
        assert path == f"/runs/{run_id}" and params == {"account_id": "owner"}
        return {"id": run_id, "status": "judging"}

    monkeypatch.setattr(upstream, "request", legacy)
    assert submissions.request_run(
        {"id": uuid4().hex, "run_id": run_id, "account_id": "owner", "language":"python311", "language_catalog":CATALOG_ID, "language_catalog_digest":CATALOG_DIGEST}, {},
    ) == {"id": run_id, "status": "judging"}


def test_core_publication_validation_stores_package_without_contest(configured, monkeypatch, tmp_path):
    submitted = b"mock uploaded ZIP fixture"
    digest = hashlib.sha256(submitted).hexdigest()
    package = tmp_path / "upload.zip"
    package.write_bytes(submitted)

    def no_contest(*args, **kwargs):
        pytest.fail("Common mode contacted Contest package validation")

    def mock_request(method, url, *, headers, **kwargs):
        assert method == "POST" and url == CORE + "/judge/v1/problems/package/validate"
        assert kwargs["timeout"].read == 300 and kwargs["timeout"].connect == 5
        assert headers["Content-Type"] == "application/zip"
        assert b"".join(kwargs["content"]) == submitted
        return httpx.Response(200, json={"data": {"document": {"title": "Fixture"}, "judge": {}}})

    monkeypatch.setattr(upstream, "request", no_contest)
    monkeypatch.setattr(core_judge.httpx, "request", mock_request)
    response = publications.prepare_request(package, digest, uuid4().hex, 1, {"account_id": "owner", "handle": "author"})
    assert response["title"] == "Fixture" and response["status"] == "pending"
    assert publications.archive_path(digest).read_bytes() == submitted


def test_core_configuration_rejects_half_configured_or_embedded_credentials():
    with pytest.raises(ValidationError):
        Config(core_judge_api_url=CORE, core_judge_token=None)
    with pytest.raises(ValidationError):
        Config(core_judge_api_url=None, core_judge_token=TOKEN)
    with pytest.raises(ValidationError):
        Config(core_judge_api_url="https://user:secret@judge.example.test/api", core_judge_token=TOKEN)
    assert Config(core_judge_api_url=CORE, core_judge_token=TOKEN).core_judge_api_url is not None
