import json
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from pydantic import SecretStr

from problems_service.config import settings
from problems_service.db import connect, init_db
from problems_service.main import app


def test_public_catalog_counts_people_separately_and_ranks_only_judged_public_activity(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "core_judge_api_url", None)
    monkeypatch.setattr(settings, "judge_token", SecretStr("test-bridge-authorization" * 2))
    init_db()
    written = datetime.now(timezone.utc)
    recent = (written - timedelta(days=2)).isoformat()
    ancient = (written - timedelta(days=60)).isoformat()
    approved_at = (written - timedelta(days=1)).isoformat()
    document = {
        "title": "정렬", "statement": "정렬하세요.", "languages": ["cpp17", "python311", "unsupported"],
        "default_language": "ko", "translations": {"en": {"title": "Sort", "statement": "Sort."}},
        "time_limit_ms": 1000, "memory_limit_mb": 128,
    }
    (tmp_path / "catalog-sources.json").write_text(json.dumps({"one": "2020 UCPC"}))
    judge = {
        "testcases": [{"input": "secret-test-data"}],
        "resources": [{"role": "checker", "path": "secret-checker"}, {"role": "interactor", "path": "secret-actor"}],
        "subtasks": [{"points": 10}],
        "language_resource_limits": {
            "python311": {"memory_limit_mb": 448, "disable_auto_adjustment": True, "key": "secret-key"},
            "unsupported": {"time_limit_ms": 3000},
        },
        "effective_language_limits": {
            "cpp17": {"time_limit_ms": True, "memory_limit_mb": 128, "automatic_adjustment": False},
            "python311": {
                "time_limit_ms": 32000, "memory_limit_mb": 448, "automatic_adjustment": True, "key": "secret-key",
            },
            "java8": {"time_limit_ms": 3000, "memory_limit_mb": 272, "automatic_adjustment": True},
        },
    }
    publish = """
        INSERT INTO publications(id, source_kind, source_id, source_revision, digest, author_id, author_name,
                                 title, document, judge_spec, status, requested_at, reviewed_at)
        VALUES (?, 'editor', ?, 1, ?, 'secret-author-id', 'author', ?, ?, ?, ?, ?, ?)
    """
    with connect() as db:
        db.executemany(publish, [
            (1, "one", "pkg-one", "정렬", json.dumps(document), json.dumps(judge), "approved", ancient, approved_at),
            (2, "two", "pkg-two", "그래프", json.dumps(document), json.dumps(judge), "approved", recent, recent),
            (3, "three", "pkg-three", "비공개 출제 중", json.dumps(document), json.dumps(judge), "pending", recent, None),
            (4, "four", "pkg-four", "기존 문제", json.dumps({"time_limit_ms": 1000, "memory_limit_mb": 128}),
             "{}", "approved", ancient, None),
            (10, "ten", "pkg-ten", "정렬 큰 번호", json.dumps(document), json.dumps(judge), "approved", ancient, ancient),
        ])
        from problems_service.catalog_sources import source_label
        from problems_service.source_registry import migrate_one
        first = db.execute("SELECT * FROM publications WHERE id=1").fetchone()
        migrated = json.loads(first["document"])
        migrate_one(db, first, migrated, source_label(first, migrated))
        db.execute("UPDATE publications SET document=? WHERE id=1", (json.dumps(migrated),))
        (tmp_path / "catalog-sources.json").unlink()
        submissions = [
            (1, "alice", "accepted", recent), (1, "alice", "accepted", recent), (1, "alice", "wrong_answer", recent),
            (1, "bob", "time_limit_exceeded", recent), (1, "carol", "accepted", ancient),
            (1, "ignored", "waiting", recent), (1, "ignored", "compile_error", recent), (1, "ignored", "system_error", recent),
            (2, "alice", "wrong_answer", recent), (2, "bob", "runtime_error", recent), (2, "carol", "wrong_answer", recent),
            (3, "private", "accepted", recent),
        ]
        db.executemany(
            "INSERT INTO submissions(id, problem_id, account_id, language, source_code, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'cpp17', 'secret-submission-code', ?, ?, ?)",
            [(str(index), pid, user, status, at, at) for index, (pid, user, status, at) in enumerate(submissions)],
        )
        db.executemany(
            "INSERT INTO workbooks (id, author_account_id, author_handle, title, description, visibility, created_at, updated_at) "
            "VALUES (?, 'secret-owner', 'writer', ?, '', ?, ?, ?)",
            [("public", "가이드", "public", recent, recent), ("private", "비공개 세트", "private", recent, recent)],
        )
        db.executemany(
            "INSERT INTO workbook_problems VALUES (?, ?, ?)",
            [("public", 1, 0), ("public", 3, 1), ("private", 1, 0), ("private", 2, 1)],
        )
    (tmp_path / "packages" / "pkg-one.zip").touch()
    client = TestClient(app)
    from problems_service.auth import ProblemsUser, optional_problems_user, require_problems_user
    assert client.get("/api/problems?state=marked").status_code == 401
    assert client.get("/api/me/bookmarks").status_code == 401
    for order, first in [("submissions_desc","1"), ("solved_desc","1"), ("acceptance_rate_asc","2"),
                         ("acceptance_rate_desc","1")]:
        result = client.get("/api/problems", params={"sort":order}).json()
        assert result["items"][0]["id"] == first
    with monkeypatch.context() as auth:
        viewer = ProblemsUser(account_id="alice", handle="alice")
        auth.setitem(app.dependency_overrides, optional_problems_user, lambda: viewer)
        auth.setitem(app.dependency_overrides, require_problems_user, lambda: viewer)
        for state, expected in [("solved", ["1"]), ("attempted", ["2"]), ("unsubmitted", ["4","10"]),
                                ("unsolved", ["2","4","10"])]:
            result = client.get("/api/problems",params={"state":state}).json()
            assert [r["id"] for r in result["items"]] == expected
        assert client.put("/api/problems/3/bookmark").status_code == 404
        for _ in range(2):
            assert client.put("/api/problems/2/bookmark").json() == ["2"]
        assert client.get("/api/problems?state=marked&q=정렬").json()["total"] == 0
        assert client.get("/api/problems?state=marked").json()["total"] == 1
        viewer = ProblemsUser(account_id="bob", handle="bob")
        assert client.get("/api/me/bookmarks").json() == []
        assert client.delete("/api/problems/2/bookmark").json() == []
        viewer = ProblemsUser(account_id="alice", handle="alice")
        assert client.get("/api/me/bookmarks").json() == ["2"]
        assert client.delete("/api/problems/2/bookmark").json() == []

    detail = client.get("/api/problems/1").json()
    assert detail["score_counts"] == [{"score": None, "count": 5}]
    with connect() as db:
        db.execute("UPDATE submissions SET score=10 WHERE status='accepted' AND problem_id=1")
        db.execute("UPDATE submissions SET score=0 WHERE status IN ('compile_error','system_error','waiting')")
        db.execute("UPDATE submissions SET score=3 WHERE id='2'")
        db.execute("UPDATE submissions SET score=0 WHERE id='3'")
    assert client.get("/api/problems/1").json()["score_counts"] == [
        {"score": 10, "count": 3}, {"score": 3, "count": 1}, {"score": 0, "count": 1},
    ]
    assert "score_counts" not in client.get("/api/problems/4").json()
    assert detail["published_at"] == approved_at
    listed = client.get("/api/problems?limit=1").json()["items"][0]
    assert listed["source_label"] == detail["source_label"] == "2020 UCPC"
    assert listed["interactive"] is detail["interactive"] is True
    assert "secret-actor" not in json.dumps(listed) and "source_id" not in listed
    assert detail["submission_count"] == 5 and detail["accepted_count"] == 3 and detail["acceptance_rate"] == 60
    assert detail["attempted_count"] == 3 and detail["solved_count"] == 2
    assert detail["verdict_counts"]["time_limit_exceeded"] == 1
    assert set(detail["verdict_counts"]).isdisjoint({"compile_error", "waiting", "system_error"})
    assert detail["score_mode"] == "ioi" and detail["source_kind"] == "editor" and detail["difficulty"] is None
    assert detail["judging_enabled"] and not client.get("/api/problems/2").json()["judging_enabled"]
    assert detail["languages"] == ["cpp17", "python311"] and detail["statement_languages"] == ["ko", "en"]
    assert detail["language_resource_limits"] == {"python311": {"memory_limit_mb": 448, "disable_auto_adjustment": True}}
    assert detail["effective_language_limits"] == {
        "python311": {"time_limit_ms": 32000, "memory_limit_mb": 448, "automatic_adjustment": True},
    }
    assert client.get("/api/problems/3").status_code == 404
    empty = client.get("/api/problems/4").json()
    assert empty["interactive"] is False and empty["source_label"] is None
    assert empty["acceptance_rate"] is None and empty["submission_count"] == 0
    assert empty["languages"] == [] and empty["statement_languages"] == [] and not empty["judging_enabled"]
    assert empty["effective_language_limits"] == {}
    assert "difficulty_provisional" not in detail
    with connect() as db:
        db.execute("""UPDATE publications SET document=json_set(document,
                   '$.difficulty_provisional', json('true')) WHERE id IN (1, 2)""")
        db.execute("UPDATE publications SET document=json_set(document,'$.difficulty','골드 III') WHERE id=1")
    ranked, pending = client.get("/api/problems?limit=2").json()["items"]
    assert ranked["difficulty"] == "골드 III" and ranked["difficulty_provisional"] is True
    assert pending["difficulty"] is None and pending["difficulty_provisional"] is True
    assert client.get("/api/problems/1").json()["difficulty_provisional"] is True
    with connect() as db:
        db.execute("""UPDATE publications SET document=json_set(document,
                   '$.difficulty_provisional', 'true') WHERE id=1""")
    assert "difficulty_provisional" not in client.get("/api/problems/1").json()

    response = client.get("/api/discovery", params={"days": 30, "limit": 2})
    data = response.json()
    assert data["window_days"] == 30
    assert [row["id"] for row in data["latest_problems"]] == ["1", "2"]
    assert "effective_language_limits" not in data["latest_problems"][0]
    assert [row["id"] for row in data["popular_problems"]] == ["1", "2"]
    assert [row["id"] for row in data["most_missed_problems"]] == ["2", "1"]
    top = data["popular_problems"][0]
    assert (top["recent_submission_count"], top["recent_attempted_count"], top["recent_accepted_count"]) == (4, 2, 2)
    assert top["recent_acceptance_rate"] == 50
    assert [row["id"] for row in data["popular_workbooks"]] == ["public"]
    assert data["popular_workbooks"][0]["recent_submission_count"] == 4
    assert data["popular_workbooks"][0]["problem_count"] == 1
    assert "secret-" not in response.text and "비공개" not in response.text
    assert client.get("/api/discovery?days=1").json()["popular_problems"] == []
    numbered = client.get("/api/problems").json()
    assert numbered["total"] == 4
    assert [row["id"] for row in numbered["items"]] == ["1", "2", "4", "10"]
    assert all("recent_submission_count" not in row for row in numbered["items"])
    assert [row["id"] for row in client.get("/api/problems", params={"sort": "number"}).json()["items"]] == ["1", "2", "4", "10"]
    page = client.get("/api/problems", params={"limit": 2, "offset": 1}).json()
    assert page["total"] == 4 and [row["id"] for row in page["items"]] == ["2", "4"]
    assert [row["id"] for row in client.get("/api/problems", params={"q": "정렬"}).json()["items"]] == ["1", "10"]
    assert [row["id"] for row in client.get("/api/problems", params={"q": "10"}).json()["items"]] == ["10"]
    assert client.get("/api/problems", params={"q": "3"}).json() == {"items": [], "total": 0}
    latest = client.get("/api/problems", params={"sort": "latest"}).json()
    assert [row["id"] for row in latest["items"]] == ["1", "2", "10", "4"]
    catalog = client.get("/api/problems", params={"sort": "most_missed", "limit": 1, "offset": 1}).json()
    assert catalog["total"] == 4 and catalog["items"][0]["id"] == "1"
    assert client.get("/api/problems", params={"sort": "popular", "q": "4"}).json()["items"][0]["id"] == "4"

    for order, expected in {
        "oldest": [4, 10, 2, 1],
        "least_popular": [10, 4, 2, 1], "popular": [1, 2, 10, 4],
        "least_missed": [10, 4, 1, 2], "most_missed": [2, 1, 10, 4],
        "submissions_asc": [4, 10, 2, 1], "submissions_desc": [1, 2, 4, 10],
        "accepted_asc": [2, 4, 10, 1], "accepted_desc": [1, 2, 4, 10],
        "solved_asc": [2, 4, 10, 1], "solved_desc": [1, 2, 4, 10],
        "acceptance_rate_asc": [2, 1, 4, 10], "acceptance_rate_desc": [1, 2, 4, 10],
        "attempted_asc": [4, 10, 1, 2], "attempted_desc": [1, 2, 4, 10],
        "solve_rate_asc": [2, 1, 4, 10], "solve_rate_desc": [1, 2, 4, 10],
    }.items():
        result = client.get("/api/problems", params={"sort": order})
        assert result.status_code == 200, result.text
        assert [int(r["id"]) for r in result.json()["items"]] == expected, order
