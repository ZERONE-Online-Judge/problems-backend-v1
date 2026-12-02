from fastapi.testclient import TestClient

from problems_service import auth
from problems_service.config import settings
from problems_service.db import connect, init_db
from problems_service.main import app


def test_publication_history_only_returns_owned_editor_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    init_db()
    with connect() as db:
        db.executemany(
            """
            INSERT INTO publications
              (source_kind, source_id, source_revision, digest, author_id,
               author_name, title, document, judge_spec, status, requested_at)
            VALUES (?, ?, 1, ?, ?, 'test-author', ?, '{}', '{}', ?, '2026-01-10T00:00:00+00:00')
            """,
            [
                ("editor", "source-a", "test-hash-1", "member-a", "첫 번째 제안", "approved"),
                ("editor", "source-b", "test-hash-2", "member-a", "두 번째 제안", "pending"),
                ("editor", "source-c", "test-hash-3", "member-b", "공개하지 않을 다른 요청", "pending"),
                ("contest", "source-d", "test-hash-4", "member-a", "대회 문제", "approved"),
            ],
        )
    client = TestClient(app)
    assert client.get("/api/me/publications").status_code == 401
    monkeypatch.setitem(
        app.dependency_overrides,
        auth.require_problems_user,
        lambda: auth.ProblemsUser(account_id="member-a", handle="test-author"),
    )
    response = client.get("/api/me/publications", params={"limit": 1, "offset": 0})
    assert response.status_code == 200
    assert response.json() == {
        "total": 2,
        "items": [
            {
                "id": "2", "title": "두 번째 제안", "status": "pending",
                "source_revision": 1, "created_at": "2026-01-10T00:00:00+00:00",
                "review_note": None, "problem_id": None, "source_problem_id": "source-b",
            }
        ],
    }
    second = client.get("/api/me/publications", params={"limit": 1, "offset": 1}).json()
    assert second["items"][0]["problem_id"] == "1"
    assert not {"account_id", "email", "digest", "judge_spec"}.intersection(second["items"][0])


def test_random_problem_is_public_and_unavailable_problem_cannot_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "judge_token", None)
    monkeypatch.setattr(settings, "core_judge_token", None)
    init_db()
    client = TestClient(app)
    assert client.get("/api/problems/random").status_code == 404
    with connect() as db:
        db.executemany(
            """
            INSERT INTO publications
              (source_kind, source_id, source_revision, digest, author_id,
               author_name, title, document, judge_spec, status, requested_at)
            VALUES ('editor', ?, 1, ?, 'member-a', 'test-author', '문제',
                    '{"languages":["cpp17"]}', '{}', ?, '2026-01-10T00:00:00+00:00')
            """,
            [("first", "test-hash-1", "pending"), ("second", "test-hash-2", "approved")],
        )
    assert client.get("/api/problems/random").json() == {"id": "2"}
    monkeypatch.setitem(
        app.dependency_overrides,
        auth.require_problems_user,
        lambda: auth.ProblemsUser(account_id="member-a", handle="test-author"),
    )
    response = client.post(
        "/api/problems/2/submissions", json={"language": "cpp17", "source_code": "int main() {}"},
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "problems_judging_unavailable"
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM submissions").fetchone()[0] == 0
