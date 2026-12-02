import json

from fastapi.testclient import TestClient
from pydantic import SecretStr

from problems_service.config import settings
from problems_service.db import connect, init_db, now
from problems_service.main import app


PREFIX = "/api/internal/core-admin"
TOKEN = "problems-core-admin-bridge-fixture-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ADMIN = {**AUTH, "X-Core-Admin-Actor": "5f521c48-c2be-4c40-93d1-ec016d913e64"}


def test_admin_metrics_and_publication_decisions(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    init_db()
    document = {
        "statement": "두 수를 더하세요.", "languages": ["python3"],
        "default_language": "ko", "translations": {}, "time_limit_ms": 1000,
        "memory_limit_mb": 128,
    }
    with connect() as db:
        db.execute(
            """INSERT INTO publications(source_kind, source_id, source_revision, digest, author_id,
                author_name, title, document, judge_spec, status, requested_at)
            VALUES ('editor', 'fixture', 1, 'digest', 'private-account', 'writer',
                '두 수의 합', ?, ?, 'pending', ?)""",
            (json.dumps(document), json.dumps({"subtasks": [], "testcases": [{"input": "private-testcase"}]}), now()),
        )
    client = TestClient(app)
    monkeypatch.setattr(settings, "core_admin_token", None)
    assert client.get(PREFIX + "/overview", headers=AUTH).status_code == 503
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(TOKEN))
    assert client.get(PREFIX + "/overview").status_code == 401
    assert client.get(PREFIX + "/reviews/1").status_code == 401
    assert client.post(PREFIX + "/reviews/1", json={"decision": "approve"}).status_code == 401
    assert client.get("/api/reviews", headers=AUTH).status_code != 200

    response = client.get(PREFIX + "/overview?days=2", headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    stats = response.json()["data"]
    assert stats["summary"]["pending_reviews"] == 1
    assert stats["series"]["review_requests"][-1]["count"] == 1
    listing = client.get(PREFIX + "/reviews", headers=AUTH)
    assert listing.json()["data"]["total"] == 1
    assert listing.json()["data"]["items"][0]["status"] == "pending"
    review = client.get(PREFIX + "/reviews/1", headers=AUTH)
    assert review.json()["data"]["description"] == document["statement"]
    assert client.post(PREFIX + "/reviews/1", headers=AUTH, json={"decision": "approve"}).status_code == 422
    assert client.post(PREFIX + "/reviews/1", headers=ADMIN, json={"decision": "reject"}).status_code == 422

    approved = client.post(PREFIX + "/reviews/1", headers=ADMIN, json={"decision": "approve"})
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["status"] == "approved"
    assert client.post(PREFIX + "/reviews/1", headers=ADMIN, json={"decision": "approve"}).status_code == 409
    assert client.get(PREFIX + "/reviews", headers=AUTH).json()["data"]["total"] == 0
    with connect() as db:
        assert db.execute("SELECT reviewer_id FROM publications WHERE id=1").fetchone()[0] == ADMIN["X-Core-Admin-Actor"]
    for payload in (response.text, listing.text, review.text, approved.text):
        assert TOKEN not in payload
        assert "private-testcase" not in payload
        assert "private-account" not in payload


def test_admin_judge_actor_lookup_is_bounded_and_uses_exact_submissions(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(TOKEN))
    init_db()
    job_id = "f" * 32
    owner = "439ecd8d-477a-4ab1-9669-45f86627340c"
    with connect() as db:
        db.execute(
            """INSERT INTO publications(source_kind, source_id, source_revision, digest,
                author_id, author_name, title, document, judge_spec, status, requested_at)
            VALUES ('editor', 'fixture', 1, 'digest', 'other', 'writer', '문제', '{}', '{}', 'approved', ?)""",
            (now(),),
        )
        db.execute(
            """INSERT INTO submissions(id, problem_id, account_id, language, source_code,
                created_at, updated_at) VALUES (?,1,?,'python311','private source',?,?)""",
            (job_id, owner, now(), now()),
        )
    client = TestClient(app)
    path = PREFIX + "/judge-actors"
    payload = {"job_ids": [job_id, "0" * 32]}
    assert client.post(path, json=payload).status_code == 401
    assert client.post(path, headers=AUTH, json={"job_ids": [job_id] * 41}).status_code == 422
    response = client.post(path, headers=AUTH, json=payload)
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    assert response.json()["data"] == {"submissions": {job_id: {"kind": "person", "account_id": owner}}}
    assert "private source" not in response.text and "writer" not in response.text
