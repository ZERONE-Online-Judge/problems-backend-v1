import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from problems_service.config import settings
from problems_service.db import connect, init_db
from problems_service.main import app


GROUPS = "/api/groups"
WORKBOOKS = "/api/workbooks"


def signed_in(handle):
    return {"Authorization": "Bearer " + handle}


def group(visibility="private"):
    return {"name": " 알고리즘 연습 ", "description": " 함께 연습합니다. ", "visibility": visibility}


def workbook(group_id, title="연습 문제셋", visibility="public"):
    return {"title": title, "visibility": visibility, "group_id": group_id, "problem_ids": ["1", "2"]}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr("problems_service.sso.enabled", lambda: True)

    deliveries = []

    def call(action, data):
        if action == "mail":
            deliveries.append(data)
            return {"status": "queued"}
        if action == "access-token/introspect":
            handle = data["access_token"]
        elif action == "accounts/by-email" and data == {"email": "member@example.org"}:
            handle = "member"
        elif action == "accounts/by-handle" and data == {"handle": "helper"}:
            handle = "helper"
        else:
            raise HTTPException(404, detail="ZOJ 계정을 찾을 수 없습니다.")
        return {"email":handle+"@example.org","account_id": handle + "-private-id", "handle": None if handle == "unregistered" else handle}

    monkeypatch.setattr("problems_service.sso.call", call)
    init_db()
    with connect() as db:
        doc = json.dumps({"time_limit_ms": 1000, "memory_limit_mb": 128})
        db.executemany(
            "INSERT INTO publications (id, source_kind, source_id, source_revision, digest, author_id, author_name, "
            "title, document, judge_spec, status, requested_at) "
            "VALUES (?, 'editor', ?, 1, ?, 'writer-private-id', 'writer', '연습 문제', ?, '{}', 'approved', ?)",
            [(pid, str(pid), str(pid), doc, datetime.now(timezone.utc).isoformat()) for pid in (1, 2)],
        )
    browser = TestClient(app)
    browser.deliveries = deliveries
    return browser


def test_private_group_members_workbooks_progress_and_board(client):
    owner, member, helper, outsider = (signed_in(name) for name in ("owner", "member", "helper", "outsider"))
    assert client.post(GROUPS, json=group()).status_code == 401
    assert client.post(GROUPS, json=group(), headers=signed_in("unregistered")).status_code == 409
    created = client.post(GROUPS, json=group(), headers=owner)
    assert created.status_code == 201, created.text
    group_id = created.json()["id"]
    path = f"{GROUPS}/{group_id}"
    assert client.get(GROUPS).json()["total"] == 0
    assert client.get(GROUPS, params={"scope": "mine"}, headers=owner).json()["items"][0]["role"] == "owner"
    assert client.get(path).status_code == 404
    assert client.post(path + "/join", headers=outsider).status_code == 404
    assert client.post(path + "/invitations", json={"identifier": "helper"}, headers=outsider).status_code == 404

    invite_path = path + "/invitations"
    invited = client.post(invite_path, json={"identifier": "member@example.org"}, headers=owner)
    assert invited.status_code == 200 and invited.json()["target_handle"] == "member"
    assert "@" not in invited.text and "private-id" not in invited.text
    duplicate = client.post(invite_path, json={"identifier": "member@example.org"}, headers=owner).json()
    assert duplicate["id"] == invited.json()["id"] and invited.json()["mail_queued"]
    assert len(client.deliveries) == 1 and client.deliveries[0]["recipient"] == "member@example.org"
    assert client.deliveries[0]["body_text"].endswith("groups?scope=invitations")
    assert group_id not in client.deliveries[0]["body_html"]
    assert client.get(path, headers=owner).json()["sent_invitations"][0]["status"] == "pending"
    mailbox = client.get(GROUPS + "/invitations", headers=member).json()["items"]
    assert mailbox[0]["id"] == invited.json()["id"]
    decision = GROUPS + "/invitations/" + invited.json()["id"]
    assert client.post(decision, json={"decision": "accept"}, headers=outsider).status_code == 404
    assert client.post(decision, json={"decision": "accept"}, headers=member).json() == {"group_id": group_id, "status": "accepted"}
    assert client.post(decision, json={"decision": "decline"}, headers=member).status_code == 409

    second = client.post(invite_path, json={"identifier": "HELPER"}, headers=owner).json()
    assert client.post(GROUPS + "/invitations/" + second["id"], json={"decision": "accept"}, headers=helper).status_code == 200
    assert client.post(WORKBOOKS, json=workbook(group_id), headers=member).status_code == 403
    assert client.put(path + "/members/helper/role", json={"role": "admin"}, headers=owner).status_code == 200
    created_sets = [
        client.post(WORKBOOKS, json=workbook(group_id, title=f"연습 {index}"), headers=helper)
        for index in range(2)
    ]
    assert all(response.status_code == 201 for response in created_sets)
    set_id = created_sets[0].json()["id"]
    set_path = f"{WORKBOOKS}/{set_id}"
    assert client.get(set_path).status_code == 404
    assert client.get(set_path, headers=member).json()["is_public"] is False
    assert client.put(set_path + "/favorite", headers=member).status_code == 404
    assert client.get(set_path, headers=member).json()["can_edit"] is False
    assert client.get(set_path, headers=owner).json()["can_edit"] is True
    assert client.put(set_path, headers=member, json=workbook(group_id)).status_code == 403
    assert client.put(set_path, headers=owner, json=workbook(None)).status_code == 422
    assert client.get(path, headers=member).json()["workbook_count"] == 2
    assert client.get(WORKBOOKS).json()["total"] == 0
    assert client.get("/api/overview").json()["workbook_count"] == 0
    assert client.get("/api/workbook-count", headers=helper).json()["total"] == 2
    assert client.get("/api/workbook-count", headers=owner).json()["total"] == 0
    assert client.get("/api/workbook-count").json()["total"] == 0

    created_at = datetime.now(timezone.utc)
    rows = [
        (1, "member", "accepted", -60), (1, "member", "wrong_answer", 1),
        (1, "member", "accepted", 2), (1, "member", "accepted", 3), (2, "member", "system_error", 4),
        (2, "helper", "wrong_answer", 4), (2, "outsider", "accepted", 4),
    ]
    with connect() as db:
        db.executemany(
            "INSERT INTO submissions (id, problem_id, account_id, language, source_code, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'cpp17', 'private-source', ?, ?, ?)",
            [
                (str(index), problem_id, learner + "-private-id", status, at, at)
                for index, (problem_id, learner, status, sec) in enumerate(rows)
                for at in ((created_at + timedelta(seconds=sec)).isoformat(),)
            ],
        )
    overview = client.get(path, headers=member).json()
    assert [w["my_progress"]["solved_count"] for w in overview["workbooks"]] == [1, 1]
    assert "sent_invitations" not in overview
    assert "sent_invitations" not in client.get(path, headers=helper).json()
    assert all(x["status"] == "accepted" for x in client.get(path, headers=owner).json()["sent_invitations"])
    assert client.deliveries[1]["recipient"] == "helper@example.org"
    progress = f"{path}/workbooks/{set_id}/progress"
    assert client.get(progress, headers=outsider).status_code == 404
    score = client.get(progress, headers=member).json()
    assert score["problem_count"] == 2
    assert [(row["handle"], row["attempted_count"], row["solved_count"]) for row in score["items"]] == [
        ("member", 1, 1), ("helper", 1, 0), ("owner", 0, 0),
    ]
    assert score["items"][2]["last_activity_at"] is None
    mine = client.get(set_path, headers=member).json()["my_progress"]
    assert mine == {
        "attempted_count": 1, "solved_count": 1,
        "problem_ids_attempted": ["1"], "problem_ids_solved": ["1"],
    }
    assert client.get("/api/discovery").json()["popular_workbooks"] == []

    post_path = path + "/posts"
    posted = client.post(post_path, headers=member, json={"title": "연습 공지", "body": "그룹 글입니다."})
    assert posted.status_code == 201
    assert posted.json()["can_edit"] and posted.json()["edited_at"] is None
    assert client.get(post_path, headers=outsider).status_code == 404
    assert client.get(post_path, headers=owner).json()["items"][0]["can_delete"] is True
    thread = post_path + "/" + posted.json()["id"]
    changes = {"title": "수정된 연습 공지", "body": "수정된 글입니다."}
    assert client.put(thread, headers=helper, json=changes).status_code == 403
    edited = client.put(thread, headers=member, json=changes).json()
    assert edited["title"] == changes["title"] and edited["edited_at"]
    comments = thread + "/comments"
    assert client.post(comments, headers=outsider, json={"body": "비회원 글"}).status_code == 404
    note = client.post(comments, headers=owner, json={"body": " 의견입니다. "})
    assert note.status_code == 201 and note.json()["body"] == "의견입니다."
    assert client.get(comments, headers=member).json()["items"][0]["can_delete"] is False
    assert client.delete(comments + "/" + note.json()["id"], headers=member).status_code == 403
    assert client.get(comments, headers=outsider).status_code == 404
    assert client.delete(thread, headers=helper).status_code == 204
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM study_group_comments").fetchone()[0] == 0
    assert client.delete(path + "/members/me", headers=owner).status_code == 409
    assert client.delete(path + "/members/me", headers=helper).status_code == 204
    assert client.get(set_path, headers=helper).status_code == 404
    assert client.get(WORKBOOKS, headers=helper, params={"scope": "mine"}).json()["total"] == 0
    assert client.delete(path, headers=owner).status_code == 204
    assert client.get(set_path).status_code == 404
    detached = client.get(set_path, headers=helper).json()
    assert detached["group_id"] is None and detached["visibility"] == "private"


def test_public_group_only_lists_public_sets_and_accepts_direct_join(client):
    owner, member = signed_in("owner"), signed_in("member")
    group_id = client.post(GROUPS, json=group("public"), headers=owner).json()["id"]
    path = f"{GROUPS}/{group_id}"
    public = client.post(WORKBOOKS, json=workbook(group_id), headers=owner).json()
    client.post(WORKBOOKS, json=workbook(group_id, visibility="private"), headers=owner)
    guest = client.get(path).json()
    assert guest["role"] is None and guest["members"] == [] and guest["workbook_count"] == 1
    assert guest["workbooks"][0]["id"] == public["id"]
    assert client.get(path + "/posts", headers=member).status_code == 403
    assert client.post(path + "/join", headers=member).json()["workbook_count"] == 2
    assert client.post(path + "/join", headers=member).json()["member_count"] == 2
    assert client.put(path, json=group("private"), headers=owner).status_code == 200
    assert client.get(path).status_code == 404
    assert client.get(f"{WORKBOOKS}/{public['id']}").status_code == 404


def test_scheduled_practices_scope_progress_to_group_members_and_time_window(client, monkeypatch):
    owner, member, helper, outsider = (signed_in(name) for name in ("owner", "member", "helper", "outsider"))
    clock = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr("problems_service.groups.now", lambda: clock.isoformat())
    group_id = client.post(GROUPS, json=group("public"), headers=owner).json()["id"]
    group_path = f"{GROUPS}/{group_id}"
    path = f"{group_path}/practices"
    set_id = client.post(WORKBOOKS, json=workbook(group_id, visibility="private"), headers=owner).json()["id"]
    other_group = client.post(GROUPS, json=group("public"), headers=owner).json()["id"]
    other_set = client.post(WORKBOOKS, json=workbook(other_group), headers=owner).json()["id"]
    assert client.post(group_path + "/join", headers=helper).status_code == 200
    assert client.put(group_path + "/members/helper/role", json={"role": "admin"}, headers=owner).status_code == 200

    clock += timedelta(minutes=10)
    assert client.post(group_path + "/join", headers=member).status_code == 200
    payload = {"name": " 오전 연습 ", "workbook_id": set_id,
               "starts_at": "2026-01-01T09:00:00+09:00", "ends_at": "2026-01-01T09:20:00+09:00"}
    assert client.get(path).status_code == 401
    assert client.get(path, headers=outsider).status_code == 403
    assert client.post(path, json=payload, headers=member).status_code == 403
    assert client.post(path, json=payload | {"workbook_id": other_set}, headers=owner).status_code == 404
    for dates in ({"starts_at": 1767225600}, {"starts_at": "2026-01-01T09:00:00"}, {"ends_at": payload["starts_at"]}):
        assert client.post(path, json=payload | dates, headers=owner).status_code == 422
    first = client.post(path, json=payload, headers=helper)
    assert first.status_code == 201, first.text
    recorded = first.json()
    detail_path = path + "/" + recorded["id"]
    assert recorded["name"] == "오전 연습" and recorded["workbook_title"] == "연습 문제셋"
    assert recorded["starts_at"] == "2026-01-01T00:00:00+00:00" and recorded["state"] == "running"
    assert client.get(f"{GROUPS}/{other_group}/practices/{recorded['id']}", headers=owner).status_code == 404
    assert client.get(detail_path, headers=outsider).status_code == 403
    assert client.put(detail_path, json=payload | {"workbook_id": other_set}, headers=helper).status_code == 404

    later = {"starts_at": "2026-01-01T01:00:00Z", "ends_at": "2026-01-01T02:00:00Z", "name": "다음 연습"}
    second = client.post(path, json=payload | later, headers=owner).json()
    assert second["state"] == "scheduled"
    listed = client.get(path, params={"limit": 1}, headers=member).json()
    assert listed["total"] == 2 and listed["items"][0]["id"] == second["id"]
    assert listed["items"][0]["can_manage"] is False and "progress" not in listed["items"][0]
    edited = client.put(path + "/" + second["id"], json=payload | later | {"name": "다음 연습 확정"}, headers=owner)
    assert edited.status_code == 200 and edited.json()["name"] == "다음 연습 확정"

    submissions = [
        ("owner", 2, "accepted", "2025-12-31T23:59:59+00:00"), ("owner", 1, "accepted", "2026-01-01T00:00:00+00:00"),
        ("member", 1, "accepted", "2026-01-01T00:09:59+00:00"), ("member", 1, "wrong_answer", "2026-01-01T00:10:00+00:00"),
        ("member", 1, "accepted", "2026-01-01T00:20:00+00:00"), ("member", 2, "accepted", "2026-01-01T00:19:59+00:00"),
        ("member", 2, "accepted", "2026-01-01T00:11:00+00:00"), ("member", 1, "compile_error", "2026-01-01T00:19:59.500000+00:00"),
        ("helper", 2, "system_error", "2026-01-01T00:11:00+00:00"), ("outsider", 1, "accepted", "2026-01-01T00:11:00+00:00"),
    ]
    with connect() as db:
        db.executemany(
            "INSERT INTO submissions (id, problem_id, account_id, language, source_code, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'cpp17', 'private-source', ?, ?, ?)",
            [(str(i), problem_id, handle + "-private-id", status, at, at)
             for i, (handle, problem_id, status, at) in enumerate(submissions)],
        )
    clock += timedelta(minutes=10)
    detail = client.get(detail_path, headers=member).json()
    assert not detail["can_manage"] and detail["state"] == "ended"
    assert detail["progress"] == {"problem_count": 2, "items": [
        {"handle": "member", "user_tier": "새싹", "attempted_count": 2, "solved_count": 1, "last_activity_at": "2026-01-01T00:19:59+00:00"},
        {"handle": "owner", "user_tier": "새싹", "attempted_count": 1, "solved_count": 1, "last_activity_at": "2026-01-01T00:00:00+00:00"},
        {"handle": "helper", "user_tier": "미배정", "attempted_count": 0, "solved_count": 0, "last_activity_at": None},
    ]}
    assert "private-" not in str(detail)
    assert client.delete(detail_path, headers=member).status_code == 403
    assert client.delete(detail_path, headers=helper).status_code == 204
    assert client.get(path, headers=member).json()["total"] == 1
    assert client.delete(f"{WORKBOOKS}/{set_id}", headers=owner).status_code == 204
    assert client.get(path, headers=member).json()["total"] == 0


def test_group_column_migration_retains_legacy_workbooks(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with sqlite3.connect(tmp_path / "problems.sqlite3") as legacy:
        legacy.executescript("""
            CREATE TABLE workbooks (id TEXT PRIMARY KEY, author_account_id TEXT, author_handle TEXT,
                title TEXT, description TEXT, visibility TEXT, created_at TEXT, updated_at TEXT);
            INSERT INTO workbooks VALUES ('legacy', 'acct', 'owner', '기존 문제셋', '', 'public', 'a', 'a');
        """)
    init_db()
    init_db()
    data = TestClient(app).get(WORKBOOKS).json()
    assert data["total"] == 1 and data["items"][0]["group_id"] is None


def test_group_counts_and_transfer_require_current_owner(client):
    owner, member = signed_in("owner"), signed_in("member")
    path = GROUPS + "/" + client.post(GROUPS, headers=owner, json=group()).json()["id"]
    counts = GROUPS + "/counts"
    assert client.get(counts).status_code == 401
    assert client.get(counts, headers=owner).json() == {"mine": 1, "invitations": 0}
    invitation = client.post(path + "/invitations", json={"identifier": "member@example.org"}, headers=owner).json()
    assert client.get(counts, headers=member).json() == {"mine": 0, "invitations": 1}
    transfer = path + "/members/member/ownership"
    assert client.put(transfer, headers=owner).status_code == 404
    client.post(GROUPS + "/invitations/" + invitation["id"], headers=member, json={"decision": "accept"})
    assert client.get(counts, headers=member).json() == {"mine": 1, "invitations": 0}
    assert client.put(transfer, headers=member).status_code == 403
    assert client.put(path + "/members/owner/ownership", headers=owner).status_code == 409
    data = client.put(transfer, headers=owner).json()
    assert data["owner_handle"] == "member" and data["role"] == "member"
    assert "sent_invitations" not in data and sum(m["role"] == "owner" for m in data["members"]) == 1
    assert client.delete(path, headers=owner).status_code == 403
    assert client.delete(path + "/members/me", headers=member).status_code == 409
    assert client.delete(path + "/members/me", headers=owner).status_code == 204
    assert client.get(counts, headers=owner).json()["mine"] == 0
    assert client.delete(path, headers=member).status_code == 204


def test_copy_public_workbook_into_group_and_export_without_moving_source(client):
    owner, author, member = map(signed_in, ("owner", "author", "member"))
    gid = client.post(GROUPS, headers=owner, json=group("public")).json()["id"]
    group_url = f"{GROUPS}/{gid}"
    assert client.post(group_url + "/join", headers=member).is_success
    path = group_url + "/workbook-copies"
    original = workbook(None, "연습 1") | {"problem_ids": ["2", "1"], "description": "순서를 지켜 주세요."}
    src = client.post(WORKBOOKS, headers=author, json=original).json()
    data = {"workbook_id": src["id"], "updated_at": src["updated_at"], "direction": "import"}
    assert client.post(path, json=data).status_code == 401
    assert client.post(path, json=data, headers=member).status_code == 403
    assert client.post(path, json=data, headers=author).status_code == 403
    assert client.post(path, json=data | {"visibility": "public"}, headers=owner).status_code == 422
    assert client.post(path, json=data | {"updated_at": "stale"}, headers=owner).status_code == 409
    assert client.post(path, json=data | {"direction": "export"}, headers=owner).status_code == 404
    clone = client.post(path, json=data, headers=owner).json()
    assert clone["id"] != src["id"] and clone["group_id"] == gid and not clone["is_public"]
    assert clone["visibility"] == "private" and clone["description"] == original["description"]
    assert [str(p["id"]) for p in clone["problems"]] == ["2", "1"]
    assert client.get(WORKBOOKS + "/" + clone["id"], headers=author).status_code == 404
    export = {"workbook_id": clone["id"], "updated_at": clone["updated_at"], "direction": "export"}
    assert client.post(path, json=export, headers=member).status_code == 403
    assert client.put(group_url + "/members/member/role", json={"role":"admin"}, headers=owner).is_success
    copy = client.post(path, json=export, headers=member).json()
    assert copy["id"] not in {src["id"], clone["id"]} and copy["group_id"] is None
    assert copy["visibility"] == "private" and copy["author_handle"] == "member"
    assert client.get(WORKBOOKS + "/" + copy["id"], headers=owner).status_code == 404
    published = client.post(path, json=export | {"visibility":"public"}, headers=owner).json()
    assert published["is_public"] and published["group_id"] is None
    assert client.get(WORKBOOKS + "/" + published["id"]).status_code == 200
    assert client.get(WORKBOOKS + "/" + clone["id"]).status_code == 404
    assert client.get(group_url, headers=owner).json()["workbook_count"] == 1
    assert client.put(WORKBOOKS + "/" + src["id"], headers=author, json=original | {"visibility":"private"}).is_success
    assert client.post(path, json=data, headers=owner).status_code == 404
    with connect() as db:
        db.execute("UPDATE publications SET status='rejected' WHERE id=2")
    assert client.post(path, json=export, headers=owner).status_code == 409
    with connect() as db:
        assert db.execute("SELECT count(*) FROM workbooks").fetchone()[0] == 4

def test_public_invite_link_identifies_only_the_public_group(client):
    owner = signed_in("owner")
    gid = client.post(GROUPS, json=group("public"), headers=owner).json()["id"]
    result = client.post(f"{GROUPS}/{gid}/invitations", json={"identifier": "member@example.org"}, headers=owner)
    assert result.json()["mail_queued"]
    message = client.deliveries[0]
    assert message["body_text"].endswith(f"groups?scope=invitations&group={gid}")
    assert f"groups?scope=invitations&amp;group={gid}" in message["body_html"]
    assert result.json()["id"] not in message["body_text"]


def test_cancel_only_outstanding_invites_by_inviter_or_owner(client, monkeypatch):
    owner, helper, guest, member = map(signed_in, ("owner", "helper", "guest", "member"))
    path = GROUPS + "/" + client.post(GROUPS, headers=owner, json=group("public")).json()["id"]
    for handle, headers in [("guest", guest), ("helper", helper)]:
        assert client.post(path + "/join", headers=headers).is_success
        assert client.put(path + f"/members/{handle}/role", headers=owner, json={"role": "admin"}).is_success
    sent = path + "/invitations"
    def invite(headers):
        return client.post(sent, json={"identifier": "member@example.org"}, headers=headers).json()["id"]

    original = invite(helper)
    monkeypatch.setattr("problems_service.sso.public_profiles", lambda ids: {
        "member-private-id": {"handle":"member", "avatar_emoji":"🐈"}})
    item, = client.get(path, headers=helper).json()["sent_invitations"]
    assert item["avatar_emoji"] == "🐈" and "private-id" not in str(item)
    assert "sent_invitations" not in client.get(path, headers=guest).json()
    assert client.delete(sent + "/" + original, headers=guest).status_code == 404
    assert client.delete(sent + "/" + original, headers=member).status_code == 403
    assert client.delete(sent + "/" + original, headers=helper).status_code == 204
    assert client.get(GROUPS + "/counts", headers=member).json()["invitations"] == 0
    assert client.get(GROUPS + "/invitations", headers=member).json()["items"] == []
    assert client.post(GROUPS + "/invitations/" + original, headers=member, json={"decision":"accept"}).status_code == 404
    replacement = invite(helper)
    assert replacement != original
    assert client.delete(sent + "/" + original, headers=owner).status_code == 404
    assert client.delete(sent + "/" + replacement, headers=owner).status_code == 204
    accepted = invite(owner)
    assert client.post(GROUPS + "/invitations/" + accepted, headers=member, json={"decision":"accept"}).is_success
    assert client.delete(sent + "/" + accepted, headers=owner).status_code == 409
    assert client.get(path,headers=member).json()["role"] == "member"
