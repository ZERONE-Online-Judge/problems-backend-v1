from time import time
from pydantic import SecretStr
from problems_service.inbox_protocol import InboxRequest
from problems_service.config import settings
from problems_service.db import connect
from test_practice_filters import insert
from test_submission_sharing import another_problem, create, finish, sharing, headers
from test_revisions import problem


def call(client, user="author", action="list", key="", audience="problems", offset=0):
    req = InboxRequest(action=action, account_id=user, issued_at=int(time()), notification_id=key, offset=offset)
    signature = req.signature(audience, settings.sso_client_secret)
    return client.post("/api/services/inbox", headers={"X-ZOJ-Inbox": signature}, json=req.model_dump())


def test_practice_notices_and_account_stats(sharing, monkeypatch):
    client, _ = sharing
    another_problem(4984)
    entry = create(client, problem_id=4984)
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr("p"*40))
    assert call(client, audience="contest").status_code == 401
    assert call(client).json()["items"] == []
    finish(entry["id"], score=None)
    finish(entry["id"], score=None)
    result = call(client)
    assert result.json()["total_count"] == 1 and "private-source-marker" not in result.text
    item = result.json()["items"][0]
    assert "정답" in item["title"]
    assert item["href"] == "/problems/4984?view=mine"
    assert call(client, "reader", "read", item["id"]).status_code == 404
    assert call(client, action="read-all").json()["updated_count"] == 1
    assert call(client).json()["unread_count"] == 0
    stats = call(client, action="stats").json()
    assert stats["solved_count"] == 1 and stats["rating"]["score"] > 0
    assert stats["submission_count"] == 1 and "top_problems" not in stats["rating"]
    assert call(client, action="records", audience="contest").status_code == 401
    records = call(client, action="records")
    assert "private-source-marker" not in records.text
    detail = records.json()
    assert detail["languages"][0]["accepted_count"] == 1
    assert detail["solved_count"] == len(detail["problems"]) == 1
    assert detail["rating"]["base"] + detail["rating"]["bonus"] == stats["rating"]["score"]
    assert set(detail["problems"][0]) <= {"id", "title", "difficulty", "difficulty_provisional"}
    page = call(client, action="records", offset=1).json()
    assert page["problems"] == [] and "languages" not in page
    assert call(client, user="reader", action="records").json()["solved_count"] == 0
    finish(entry["id"], "wrong_answer", 52)
    detail = call(client, action="records").json()
    assert not detail["problems"] and len(detail["unsolved_problems"]) == 1
    updated = call(client).json()
    assert updated["unread_count"] == 1 and updated["items"][0]["title"] == "재채점 결과 (52점)"
    assert updated["items"][0]["href"] == item["href"]


def test_records_tier_order_across_pages(sharing, monkeypatch):
    client, _ = sharing
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr("p"*40))
    for pid in range(2, 25):
        another_problem(pid)
    with connect() as db:
        for pid in range(1, 25):
            insert(db, f"solve-{pid}", pid, status="wrong_answer" if pid == 24 else "accepted")
        insert(db, "repeat", 3)
        db.execute("""UPDATE publications SET document=json_set(document, '$.difficulty',
                   CASE WHEN id IN (3, 21) THEN '골드 I' WHEN id <> 2 THEN '실버 V' END)""")
        db.execute("UPDATE publications SET status='pending' WHERE id=23")
    recent = call(client, action="records").json()
    first = call(client, action="records-tier").json()
    second = call(client, action="records-tier", offset=20).json()
    ordered = first["problems"] + second["problems"]
    assert len(first["problems"]) == 20 and len(ordered) == first["solved_count"] == 22
    assert ordered[:-1] == recent["rating"]["top_problems"]
    assert [row["id"] for row in ordered[:3]] == ["3", "21", "1"]
    assert [row["id"] for row in ordered[-3:]] == ["20", "22", "2"]
    assert first["unsolved_problems"] == recent["unsolved_problems"]
    assert recent["problems"] != first["problems"]
    assert call(client, user="reader", action="records-tier").json()["problems"] == []
    assert call(client, action="records-tier", audience="contest").status_code == 401


def test_comments_and_milestones(sharing, monkeypatch):
    client, _ = sharing
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr("p"*40))
    for owner in ("author", "reader", "other"):
        client.put("/api/community/guide", headers=headers(owner), json={"version": 1, "accepted": True})
    path = "/api/community/posts"
    post = client.post(path, headers=headers("author"), json={"title":"test","category":"general","body":"text"}).json()
    path += "/" + post["post_id"]
    client.post(path+"/comments", headers=headers("author"), json={"body":"my own comment"})
    assert call(client).json()["items"] == []
    comment = client.post(path+"/comments", headers=headers("reader"), json={"body":"hi"}).json()
    client.post(path+"/comments", headers=headers("other"), json={"body":"reply","reply_to_id":comment["comment_id"]})
    assert call(client).json()["total_count"] == 2
    assert call(client, "reader").json()["items"][0]["type"] == "reply"
    with connect() as db:
        db.execute("ATTACH DATABASE ? AS board", (str(settings.data_dir / "community.sqlite3"),))
        db.execute("INSERT INTO board.hidden_comments VALUES (?, ?, ?)", (comment["comment_id"], "staff", "now"))
    assert call(client).json()["total_count"] == call(client, "reader").json()["total_count"] == 0
    with connect() as db:
        db.execute("ATTACH DATABASE ? AS board", (str(settings.data_dir / "community.sqlite3"),))
        db.execute("DELETE FROM board.hidden_comments WHERE comment_id=?", (comment["comment_id"],))
    assert call(client).json()["total_count"] == 2
    likes = path+"/marks/like"
    client.put(likes, headers=headers("author"))
    def events():
        return [row for row in call(client).json()["items"] if row["type"]=="likes"]
    for threshold in [5, 10]:
        with connect() as db:
            db.executemany("INSERT OR IGNORE INTO community_post_marks VALUES(?,?,'like')",
                           [(post["post_id"], str(i)) for i in range(threshold-1)])
        assert client.put(likes, headers=headers("reader")).status_code == 200
        assert len(events()) == 1 and f"{threshold}개" in events()[0]["title"]
        assert call(client, action="delete", key=events()[0]["id"]).status_code == 200
        client.delete(likes, headers=headers("reader"))
        client.put(likes, headers=headers("reader"))
        assert not events()
        client.delete(likes, headers=headers("reader"))
    client.delete(path, headers=headers("author"))
    assert call(client).json()["items"] == []
