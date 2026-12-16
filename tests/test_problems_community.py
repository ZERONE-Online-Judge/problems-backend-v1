import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from problems_service.community import router
from problems_service.config import settings
from problems_service.db import connect, init_db


POSTS = "/api/community/posts"
ALICE = {"Authorization": "Bearer alice"}
BOB = {"Authorization": "Bearer bob"}
MASTER = {"Authorization": "Bearer master"}
UNREGISTERED = {"Authorization": "Bearer unregistered"}


@pytest.fixture
def community(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    init_db()

    def identity_lookup(url, headers, timeout, **kwargs):
        handle = headers["Authorization"].removeprefix("Bearer ")
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"data": {
                "account_id": handle + "-secret-account-id",
                "handle": None if handle == "unregistered" else handle,
                "is_service_master": handle == "master",
            }},
        )

    monkeypatch.setattr("problems_service.auth.httpx.get", identity_lookup)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    return TestClient(app)


def test_public_board_and_authenticated_comments_with_moderation(community):
    payload = {"category": "question", "title": "Hello", "body": "My question"}
    assert community.post(POSTS, json=payload).status_code == 401
    assert community.post(POSTS, json=payload, headers=UNREGISTERED).status_code == 409
    created = community.post(POSTS, json=payload, headers=ALICE)
    assert created.status_code == 201
    assert created.json()["can_delete"] is True
    assert created.json()["problem_id"] is None and created.json()["problem_title"] is None
    assert "secret-account-id" not in created.text
    post_id = created.json()["post_id"]
    post_url = f"{POSTS}/{post_id}"
    assert community.get(POSTS).json()["items"][0]["can_delete"] is False
    assert community.get(POSTS, headers=ALICE).json()["items"][0]["can_delete"] is True
    assert community.get(POSTS, params={"category": "general"}).json()["total"] == 0
    assert community.get(POSTS, params={"q": "%"}).json()["total"] == 0
    assert community.get(POSTS, params={"q": "question"}).json()["total"] == 1
    commented = community.post(post_url + "/comments", json={"body": "First answer"}, headers=BOB)
    assert commented.status_code == 201
    assert commented.json()["author_handle"] == "bob"
    assert community.post(post_url + "/comments", json={"body": "Second answer"}, headers=BOB).status_code == 201
    thread = community.get(post_url, params={"comment_limit": 1}).json()
    assert thread["post"]["comment_count"] == thread["comments_total"] == 2
    assert thread["comments_next_offset"] == 1
    assert thread["comments"][0]["body"] == "First answer"
    comment_url = post_url + "/comments/" + commented.json()["comment_id"]
    assert community.delete(comment_url, headers=ALICE).status_code == 403
    assert community.delete(comment_url, headers=BOB).status_code == 200
    assert community.delete(post_url, headers=BOB).status_code == 403
    assert community.delete(post_url, headers=MASTER).status_code == 200
    assert community.get(post_url).status_code == 404
    with connect() as db:
        assert db.execute("SELECT count(*) FROM community_comments").fetchone()[0] == 0


def test_posts_may_only_reference_published_problems(community):
    with connect() as db:
        for problem_id, status in ((41, "approved"), (42, "pending"), (43, "approved"), (44, "approved")):
            db.execute(
                """INSERT INTO publications(id, source_kind, source_id, source_revision, digest, author_id,
                           author_name, title, document, judge_spec, status, requested_at)
                   VALUES (?, 'editor', ?, 1, 'digest', 'editor-id', 'author', ?, '{}', '{}', ?, 'now')""",
                (problem_id, str(problem_id), f"문제 제목 {problem_id}", status),
            )
    payload = {"category": "question", "title": "Question", "body": "Problem link"}
    assert community.post(POSTS, json={**payload, "problem_id": "42"}, headers=ALICE).status_code == 404
    assert community.post(POSTS, json={**payload, "problem_id": "99"}, headers=ALICE).status_code == 404
    posted = community.post(POSTS, json={**payload, "problem_id": "41"}, headers=ALICE)
    assert posted.status_code == 201
    linked = posted.json()
    assert linked["problem_id"] == "41" and linked["problem_title"] == "문제 제목 41"
    thread_url = f"{POSTS}/{linked['post_id']}"
    for filters in ({"category": "question"}, {"category": "question", "problem_id": "41"}):
        feed = community.get(POSTS, params=filters, headers=ALICE).json()
        assert feed["items"] == [linked] and feed["total"] == 1
    assert community.get(thread_url, headers=ALICE).json()["post"] == linked

    for problem_id, category, title in (("41", "question", "Other question"), ("41", "general", "Linked general post"),
                                       ("43", "question", "Question on another problem"), (None, "question", "Unlinked question")):
        response = community.post(
            POSTS, json=payload | {"problem_id": problem_id, "category": category, "title": title}, headers=BOB,
        )
        assert response.status_code == 201

    params = {"problem_id": "41", "category": "question", "limit": 1}
    first = community.get(POSTS, params=params).json()
    assert first["total"] == 2 and first["next_offset"] == 1
    assert first["items"][0]["title"] == "Other question"
    assert first["items"][0]["can_delete"] is False
    second = community.get(POSTS, params=params | {"offset": 1}, headers=ALICE).json()
    assert second["items"] == [posted.json()] and second["next_offset"] is None
    assert community.get(POSTS, params=params | {"q": "other"}).json()["total"] == 1
    assert community.get(POSTS, params={"problem_id": "41"}).json()["total"] == 3
    assert community.get(POSTS, params={"problem_id": "44"}).json()["total"] == 0
    assert community.get(POSTS, params={"problem_id": "0"}).status_code == 422
    for problem_id in ("42", "99"):
        assert community.get(POSTS, params={"problem_id": problem_id}, headers=MASTER).status_code == 404

    with connect() as db:
        db.execute("UPDATE publications SET status = 'rejected', title = 'private-title' WHERE id = 41")
    assert community.get(POSTS, params=params).status_code == 404
    unlinked = community.get(thread_url).json()["post"]
    assert unlinked["problem_id"] == "41" and unlinked["problem_title"] is None
    feed = community.get(POSTS, params={"category": "question"})
    assert "private-title" not in feed.text
    assert next(item for item in feed.json()["items"] if item["post_id"] == linked["post_id"]) == unlinked


def test_activity_scopes_use_account_ids_across_sessions_and_count_threads_once(community):
    for scope in ("mine", "commented"):
        assert community.get(POSTS, params={"scope": scope}).status_code == 401
    for user in (ALICE, ALICE, BOB):
        entry = community.post(POSTS, headers=user, json={
            "category": "general", "title": "Shared", "body": "Example",
        }).json()
    url = POSTS + "/" + entry["post_id"] + "/comments"
    for _ in range(2):
        assert community.post(url, headers=ALICE, json={"body": "answer"}).status_code == 201
    with connect() as db:
        db.execute("UPDATE community_posts SET author_handle='alice'")
    other = TestClient(community.app)
    mine = other.get(POSTS + "?scope=mine&limit=1&q=Shared", headers=ALICE).json()
    assert mine["total"] == 2 and mine["next_offset"] == 1
    assert other.get(POSTS + "?scope=mine&category=question", headers=ALICE).json()["total"] == 0
    assert other.get(POSTS + "?scope=mine", headers=MASTER).json()["total"] == 0
    replied = other.get(POSTS + "?scope=commented", headers=ALICE)
    assert replied.json()["total"] == 1 and replied.json()["items"][0]["post_id"] == entry["post_id"]
    assert "secret-account-id" not in replied.text
    assert other.get(POSTS + "?scope=commented", headers=BOB).json()["total"] == 0
    assert other.get(POSTS + "?scope=mine", headers=BOB).json()["total"] == 1
