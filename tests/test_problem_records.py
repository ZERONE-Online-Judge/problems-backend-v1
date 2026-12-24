from fastapi.testclient import TestClient

from problems_service.config import settings
from problems_service.db import connect, init_db
from problems_service.main import app


def test_problem_records_use_best_submission_and_public_handle(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    init_db()
    timestamp = "2026-11-30T00:00:00+00:00"
    with connect() as db:
        db.executemany(
            """
            INSERT INTO publications
              (id, source_kind, source_id, source_revision, digest, author_id,
               author_name, title, document, judge_spec, status, requested_at)
            VALUES (?, 'editor', ?, 1, ?, 'author', 'author', '문제', '{}', '{}', ?, ?)
            """,
            [(1, "one", "digest-one", "approved", timestamp), (2, "two", "digest-two", "pending", timestamp)],
        )
        db.executemany(
            """
            INSERT INTO submissions(id, problem_id, account_id, author_handle, language,
              status, source_code, runtime_ms, memory_kb, created_at, updated_at)
            VALUES (?, 1, ?, ?, ?, ?, ?, ?, 16384, ?, ?)
            """,
            [
                ("first", "alice", "alice", "cpp17", "accepted", "source-secret", 30, timestamp, timestamp),
                ("second", "alice", "alice", "cpp17", "accepted", "code", 80, timestamp, timestamp),
                ("third", "bob", "bob", "python311", "accepted", "answer", 40, timestamp, timestamp),
                ("bad-verdict", "bob", "bob", "cpp17", "wrong_answer", "short", 1, timestamp, timestamp),
                ("private", "old-identity", "private@invalid.test", "cpp17", "accepted", "x", 1, timestamp, timestamp),
            ],
        )
    client = TestClient(app)
    path = "/api/problems/1/records"
    runtime = client.get(path).json()
    assert runtime["total"] == 2
    assert [(record["author_handle"], record["runtime_ms"]) for record in runtime["items"]] == [
        ("alice", 30), ("bob", 40),
    ]
    assert all(record["user_tier"] == "새싹" for record in runtime["items"])
    assert set(runtime["items"][0]) == {
        "user_tier",
        "author_handle", "language", "score", "runtime_ms", "memory_kb", "source_bytes", "created_at",
    }
    shortest = client.get(path, params={"sort": "length", "language": "cpp17"}).json()
    assert shortest["total"] == 1 and shortest["items"][0]["source_bytes"] == 4
    assert client.get("/api/problems/2/records").status_code == 404
