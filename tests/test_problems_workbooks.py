import json

import httpx
import pytest
from fastapi.testclient import TestClient

from problems_service.config import settings
from problems_service.db import connect, init_db
from problems_service.main import app


WORKBOOKS = "/api/workbooks"
OWNER = {"Authorization": "Bearer owner"}
OTHER = {"Authorization": "Bearer other"}
UNREGISTERED = {"Authorization": "Bearer unregistered"}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    init_db()

    def identity_lookup(url, headers, timeout, **kwargs):
        handle = headers["Authorization"].removeprefix("Bearer ")
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"data": {
                "account_id": handle + "-internal-account-id",
                "handle": None if handle == "unregistered" else handle,
                "is_service_master": handle == "reviewer",
            }},
        )

    monkeypatch.setattr("problems_service.auth.httpx.get", identity_lookup)
    with connect() as db:
        for problem_id, status in ((1, "approved"), (2, "approved"), (3, "pending"), (4, "rejected")):
            db.execute(
                """INSERT INTO publications(id, source_kind, source_id, source_revision, digest, author_id,
                           author_name, title, document, judge_spec, status, requested_at)
                   VALUES (?, 'editor', ?, 1, 'digest', 'editor-internal-account-id', 'writer', ?, ?, ?, ?, 'now')""",
                (
                    problem_id, str(problem_id), f"문제 {problem_id}",
                    json.dumps({"time_limit_ms": 1000, "memory_limit_mb": 128}),
                    json.dumps({"subtasks": [], "testcases": [{"input": "secret-input"}]}),
                    status,
                ),
            )
    return TestClient(app)


def payload(**overrides):
    return {
        "title": "  기초 알고리즘  ", "description": "  그래프 모음  ", "visibility": "private",
        "problem_ids": ["2", "1"], **overrides,
    }


def test_workbook_count_combines_public_and_mine_once(client):
    path = "/api/workbook-count"
    assert client.get(path).json() == {"total": 0}
    for headers, visibility in [(OWNER, "public"), (OWNER, "private"), (OTHER, "public")]:
        assert client.post(WORKBOOKS, headers=headers, json=payload(visibility=visibility)).status_code == 201
    for headers, total in [({}, 2), (UNREGISTERED, 2), (OTHER, 2), (OWNER, 3)]:
        result = client.get(path, headers=headers)
        assert result.json() == {"total": total}
        assert "no-store" in result.headers["Cache-Control"]


def test_workbook_lifecycle_and_visibility(client):
    assert client.post(WORKBOOKS, json=payload()).status_code == 401
    assert client.post(WORKBOOKS, headers=UNREGISTERED, json=payload()).status_code == 409
    assert client.get(WORKBOOKS, params={"scope": "mine"}).status_code == 401
    assert client.get(WORKBOOKS, headers=UNREGISTERED, params={"scope": "mine"}).status_code == 409

    created = client.post(WORKBOOKS, headers=OWNER, json=payload())
    assert created.status_code == 201, created.text
    details = created.json()
    path = f"{WORKBOOKS}/{details['id']}"
    assert details["title"] == "기초 알고리즘"
    assert details["description"] == "그래프 모음"
    assert details["author_handle"] == "owner" and details["can_edit"] is True
    assert details["problem_count"] == 2
    assert [problem["id"] for problem in details["problems"]] == ["2", "1"]
    assert "internal-account-id" not in created.text and "secret-input" not in created.text
    assert client.get(WORKBOOKS).json()["total"] == 0
    assert client.get(WORKBOOKS, params={"scope": "mine"}, headers=OWNER).json()["total"] == 1
    assert client.get(WORKBOOKS, params={"scope": "mine"}, headers=OTHER).json()["total"] == 0
    assert client.get(path, headers=OWNER).headers["Cache-Control"] == "private, no-store"
    assert client.get(path).status_code == 404
    assert client.get(path, headers=OTHER).status_code == 404
    assert client.put(path, headers=OTHER, json=payload()).status_code == 404
    assert client.delete(path, headers=OTHER).status_code == 404
    assert client.get("/api/overview").json() == {"problem_count": 2, "workbook_count": 0}

    public = payload(title="그래프 입문", visibility="public", problem_ids=["1", "2"])
    updated = client.put(path, headers=OWNER, json=public)
    assert updated.status_code == 200, updated.text
    assert updated.json()["id"] == details["id"]
    assert updated.json()["created_at"] == details["created_at"]
    assert [problem["id"] for problem in updated.json()["problems"]] == ["1", "2"]
    public_detail = client.get(path)
    assert public_detail.json()["can_edit"] is False
    assert public_detail.headers["Cache-Control"] == "no-store"
    assert client.get(WORKBOOKS, params={"q": "입문"}).json()["total"] == 1
    assert client.get(WORKBOOKS, params={"q": "모음"}).json()["total"] == 1
    assert client.get(WORKBOOKS, params={"q": "%"}).json()["total"] == 0
    assert client.get(WORKBOOKS, params={"limit": 1, "offset": 1}).json() == {"items": [], "total": 1}
    assert client.get("/api/overview").json() == {"problem_count": 2, "workbook_count": 1}
    assert client.put(path, headers=OTHER, json=public).status_code == 403
    assert client.delete(path, headers=OTHER).status_code == 403

    assert client.put(path, headers=OWNER, json=payload()).status_code == 200
    assert client.get(path).status_code == 404
    assert client.get(WORKBOOKS).json()["total"] == 0

    removed = client.delete(path, headers=OWNER)
    assert removed.status_code == 204 and removed.content == b""
    assert client.get(path, headers=OWNER).status_code == 404
    assert client.get("/api/overview").json() == {"problem_count": 2, "workbook_count": 0}
    with connect() as db:
        assert db.execute("SELECT count(*) FROM workbook_problems").fetchone()[0] == 0


@pytest.mark.parametrize("problem_ids", [[], ["1", "1"], ["3"], ["4"], ["123"], ["9223372036854775808"]])
def test_only_unique_approved_problem_ids_are_allowed_without_partial_writes(client, problem_ids):
    response = client.post(WORKBOOKS, headers=OWNER, json=payload(problem_ids=problem_ids))
    assert response.status_code == 422, response.text
    with connect() as db:
        assert db.execute("SELECT count(*) FROM workbooks").fetchone()[0] == 0


def test_unavailable_problem_does_not_change_workbook_or_leak_after_unpublished(client):
    created = client.post(WORKBOOKS, headers=OWNER, json=payload(visibility="public")).json()
    path = f"{WORKBOOKS}/{created['id']}"
    invalid_edit = client.put(path, headers=OWNER, json=payload(title="바뀐 제목", problem_ids=["3"]))
    assert invalid_edit.status_code == 422
    assert client.get(path, headers=OWNER).json() == created
    with connect() as db:
        db.execute("UPDATE publications SET status = 'rejected' WHERE id = 1")
    assert client.get(WORKBOOKS).json()["items"][0]["problem_count"] == 1
    guest = client.get(path).json()
    assert guest["problem_count"] == 1 and [problem["id"] for problem in guest["problems"]] == ["2"]

    init_db()
    migrated = client.get(path).json()
    assert migrated["problems"][0]["revision"] == 2
    assert migrated["problems"][0]["revision_id"] is not None
    for item in (migrated, guest):
        for problem in item["problems"]:
            for key in ("revision", "revision_id", "revision_created_at"):
                problem.pop(key, None)
    assert migrated == guest


def test_workbook_favorites_and_reports_remain_public_and_account_scoped(client):
    workbook = client.post(WORKBOOKS, headers=OWNER, json=payload(visibility="public")).json()
    path = f"{WORKBOOKS}/{workbook['id']}"
    favorite = path + "/favorite"
    reports = path + "/reports"
    reviewer = {"Authorization": "Bearer reviewer"}
    report_list = "/api/review/workbook-reports"

    assert workbook["is_public"] and workbook["favorite_count"] == 0
    assert not workbook["is_favorite"] and not workbook["has_reported"]
    assert client.put(favorite).status_code == 401
    assert client.get(WORKBOOKS, params={"scope": "favorites"}).status_code == 401
    for _ in range(2):
        assert client.put(favorite, headers=OTHER).json() == {"is_favorite": True, "favorite_count": 1}
    assert client.put(favorite, headers=OWNER).json() == {"is_favorite": True, "favorite_count": 2}
    assert client.get(path).json()["favorite_count"] == 2
    assert not client.get(path).json()["is_favorite"]
    assert client.get(path, headers=OTHER).json()["is_favorite"] is True
    assert client.get(WORKBOOKS, params={"scope": "favorites"}, headers=OTHER).json()["total"] == 1
    second = client.post(WORKBOOKS, headers=OWNER, json=payload(title="나중 문제셋", visibility="public")).json()
    popular = client.get(WORKBOOKS, params={"sort": "popular"}).json()["items"]
    assert [item["id"] for item in popular] == [workbook["id"], second["id"]]
    ranked = client.get("/api/discovery?days=1").json()["popular_workbooks"]
    assert ranked[0]["favorite_count"] == 2 and ranked[0]["recent_submission_count"] == 0
    for _ in range(2):
        assert client.delete(favorite, headers=OTHER).json() == {"is_favorite": False, "favorite_count": 1}
    assert client.get(WORKBOOKS, params={"scope": "favorites"}, headers=OTHER).json()["total"] == 0

    assert client.post(reports, headers=OTHER, json={"reason": "  "}).status_code == 422
    assert client.post(reports, headers=OTHER, json={"reason": " 검토 부탁합니다. "}).json() == {"reported": True}
    assert client.post(reports, headers=OTHER, json={"reason": "다시 신고"}).json() == {"reported": True}
    assert client.get(path, headers=OTHER).json()["has_reported"] is True
    assert client.get(path, headers=OWNER).json()["has_reported"] is False
    assert client.get(report_list, headers=OTHER).status_code == 403
    moderation = client.get(report_list, headers=reviewer)
    assert moderation.json()["total"] == 1 and "internal-account-id" not in moderation.text
    assert moderation.json()["items"][0]["reason"] == "검토 부탁합니다."

    assert client.put(path, headers=OWNER, json=payload()).status_code == 200
    private = client.get(path, headers=OWNER).json()
    assert not private["is_public"] and not private["is_favorite"] and private["favorite_count"] == 0
    assert client.get(WORKBOOKS, params={"scope": "favorites"}, headers=OWNER).json()["total"] == 0
    assert client.put(favorite, headers=OWNER).status_code == 404
    assert client.post(reports, headers=OWNER, json={"reason": "비공개 문제셋"}).status_code == 404
    assert client.delete(path, headers=OWNER).status_code == 204
    assert client.get(report_list, headers=reviewer).json()["total"] == 1


def test_learning_steps_are_ordered_public_and_personalized(client, monkeypatch):
    from problems_service.auth import ProblemsUser
    from problems_service.seed_steps import seed

    monkeypatch.setattr("problems_service.publications.can_judge", lambda *args: True)
    owner = ProblemsUser(account_id="owner-internal-account-id", handle="owner")
    records = [dict(chapter="기초", title=f"연습 {i}", description="연습합니다.",
                    problems=[dict(id=i, title=f"문제 {i}", revision=1)]) for i in (2, 1)]
    steps = "/api/workbook-steps"
    assert seed(records, owner)["new"] == 2
    assert client.get(steps).json()["items"] == []
    with pytest.raises(ValueError):
        seed(records + records, owner, True)
    with pytest.raises(ValueError):
        seed([dict(records[0], problems=[dict(id=3, title="문제 3", revision=1)]), records[1]], owner, True)
    assert client.get(WORKBOOKS).json()["total"] == 0
    assert seed(records, owner, True)["new"] == 2
    assert seed(records, owner, True)["new"] == 0
    assert client.get(WORKBOOKS).json() == {"items": [], "total": 0}
    assert client.get(WORKBOOKS, headers=OWNER, params={"scope": "mine"}).json()["total"] == 0
    assert client.get("/api/workbook-count", headers=OWNER).json()["total"] == 0
    assert client.get("/api/overview").json()["workbook_count"] == 0
    # A normal workbook with the very same title must still be listed.
    regular = client.post(WORKBOOKS, headers=OTHER, json=payload(title="01단계 · 연습 2", visibility="public")).json()
    for sort in ("recent", "popular"):
        result = client.get(WORKBOOKS, params={"q": "연습", "sort": sort, "limit": 1}).json()
        assert result["total"] == 1 and result["items"][0]["id"] == regular["id"]
    assert client.get("/api/workbook-count").json()["total"] == 1
    assert client.get("/api/workbook-count", headers=OWNER).json()["total"] == 1
    assert client.get("/api/overview").json()["workbook_count"] == 1
    init_db()
    guest = client.get(steps)
    assert "no-store" in guest.headers["Cache-Control"]
    one, two = guest.json()["items"]
    assert one["step"] == 1 and one["chapter"] == "기초" and one["problem_count"] == 1
    assert two["step"] == 2 and "my_progress" not in one
    first, last = (WORKBOOKS + "/" + x["id"] for x in (one, two))
    assert client.get(first).json()["next_step"] == two["id"]
    assert client.get(last).json()["previous_step"] == one["id"]
    assert client.put(first + "/favorite", headers=OTHER).json()["is_favorite"]
    favorites = client.get(WORKBOOKS, headers=OTHER, params={"scope": "favorites"}).json()
    assert [item["id"] for item in favorites["items"]] == [one["id"]]
    assert client.get("/api/discovery").json()["popular_workbooks"] == []
    with connect() as db:
        for i in range(2):
            db.execute("""INSERT INTO submissions(id,problem_id,account_id,language,source_code,status,created_at,updated_at)
                          VALUES(?,2,'other-internal-account-id','cpp17','','accepted','now','now')""", (str(i),))
    def solved(headers):
        return [s["my_progress"]["solved_count"] for s in client.get(steps, headers=headers).json()["items"]]
    assert solved(OTHER) == [1, 0] and solved(OWNER) == [0, 0]
    assert client.put(first, headers=OWNER, json=payload()).status_code == 200
    with pytest.raises(ValueError):
        seed(records, owner, True)
    assert client.get(steps).json()["items"] == [two]
    assert client.get(last).json()["previous_step"] is None
    with connect() as db:
        db.execute("UPDATE publications SET status='rejected' WHERE id=1")
    assert client.get(steps).json()["items"] == []
    assert client.delete(last, headers=OWNER).status_code == 204
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM workbook_steps").fetchone()[0] == 1


def test_step_counts_full_scores_against_the_submitted_revision(client):
    book = client.post(WORKBOOKS, headers=OWNER, json=payload(visibility="public")).json()
    with connect() as db:
        db.execute("INSERT INTO workbook_steps VALUES(1,'기초',?)", (book["id"],))
        for pid, score in [(1, 15), (2, 14)]:
            revision = db.execute("""INSERT INTO problem_revisions
                (problem_id,number,digest,asset_digest,document_digest,title,document,judge_spec,actor,reason,source,created_at)
                VALUES(?,2,'d','a','t','제목','{}',?,'admin','test','editor','now')""",
                (pid, json.dumps({"subtasks": [{"points": 8}, {"points": 7}]}))).lastrowid
            db.execute("""INSERT INTO submissions(id,problem_id,account_id,language,source_code,status,created_at,
                          updated_at,score,problem_revision_id)
                          VALUES(?,?,'other-internal-account-id','cpp17','','wrong_answer','now','now',?,?)""",
                       (str(pid), pid, score, revision))
    assert client.get('/api/workbook-steps', headers=OTHER).json()['items'][0]['my_progress']['solved_count'] == 1
    assert client.get(WORKBOOKS, headers=OTHER).json()["items"] == []
    assert client.get(WORKBOOKS + '/' + book['id'], headers=OTHER).json()['my_progress']['problem_ids_solved'] == ['1']
