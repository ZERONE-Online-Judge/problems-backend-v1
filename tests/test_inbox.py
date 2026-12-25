from time import time
from pydantic import SecretStr
from problems_service.inbox_protocol import InboxRequest
from problems_service.config import settings
from problems_service.db import connect
from test_submission_sharing import create, finish, sharing, headers
from test_revisions import problem


def call(client, user="author", action="list", key="", audience="problems"):
    req = InboxRequest(action=action, account_id=user, issued_at=int(time()), notification_id=key)
    signature = req.signature(audience, settings.sso_client_secret)
    return client.post("/api/services/inbox", headers={"X-ZOJ-Inbox": signature}, json=req.model_dump())


def test_practice_notices_and_account_stats(sharing, monkeypatch):
    client, _ = sharing
    entry = create(client)
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr("p"*40))
    assert call(client, audience="contest").status_code == 401
    assert call(client).json()["items"] == []
    finish(entry["id"], score=None)
    finish(entry["id"], score=None)
    result = call(client)
    assert result.json()["total_count"] == 1 and "private-source-marker" not in result.text
    item = result.json()["items"][0]
    assert "정답" in item["title"] and "/problems/status?submission_id=" in item["href"]
    assert call(client, "reader", "read", item["id"]).status_code == 404
    assert call(client, action="read-all").json()["updated_count"] == 1
    assert call(client).json()["unread_count"] == 0
    stats = call(client, action="stats").json()
    assert stats["solved_count"] == 1 and stats["rating"]["score"] > 0
    assert stats["submission_count"] == 1 and "top_problems" not in stats["rating"]
    finish(entry["id"], "wrong_answer", 52)
    updated = call(client).json()
    assert updated["unread_count"] == 1 and updated["items"][0]["title"] == "재채점 결과 (52점)"


def test_comments_and_milestones(sharing, monkeypatch):
    client, _ = sharing
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr("p"*40))
    path = "/api/community/posts"
    post = client.post(path, headers=headers("author"), json={"title":"test","category":"general","body":"text"}).json()
    path += "/" + post["post_id"]
    client.post(path+"/comments", headers=headers("author"), json={"body":"my own comment"})
    assert call(client).json()["items"] == []
    comment = client.post(path+"/comments", headers=headers("reader"), json={"body":"hi"}).json()
    client.post(path+"/comments", headers=headers("other"), json={"body":"reply","reply_to_id":comment["comment_id"]})
    assert call(client).json()["total_count"] == 2
    assert call(client, "reader").json()["items"][0]["type"] == "reply"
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
