import json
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
                "can_access_admin": handle in ("staff", "quota"),
                "permissions": {"staff": ["problems.community.manage"], "quota": ["developer.limits.manage"]}.get(handle, []),
            }},
        )

    monkeypatch.setattr("problems_service.auth.httpx.get", identity_lookup)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    client = TestClient(app)
    for headers in (ALICE, BOB, MASTER):
        assert client.put("/api/community/guide", headers=headers, json={"version": 1, "accepted": True}).status_code == 200
    return client


def test_unseen_tracks_loaded_ids_per_account_without_requiring_a_thread_visit(community):
    def create(title):
        return community.post(POSTS, headers=ALICE, json={"title": title, "body": title, "category": "general"}).json()["post_id"]

    def unseen(headers):
        return community.get("/api/community/unseen", headers=headers).json()["unseen"]

    def mark(*ids):
        return community.put("/api/community/seen", headers=BOB, json={"post_ids": ids})

    assert not unseen(BOB)
    first, second = create("First"), create("Second")
    assert unseen(BOB)
    guest = community.get("/api/community/unseen").json()
    assert sorted(guest["post_ids"]) == sorted([first, second])
    assert community.put("/api/community/seen", json={"post_ids": [first]}).status_code == 401
    loaded = community.get(POSTS, params={"q": "First"}, headers=BOB).json()["items"]
    assert mark(loaded[0]["post_id"]).json()["unseen"]
    assert unseen(BOB)
    assert mark(second, second).json() == {"unseen": False}
    assert unseen(ALICE) and not unseen(BOB)
    latest = create("Third")
    assert unseen(BOB)
    assert mark(first, second).json()["unseen"]
    assert community.delete(POSTS + "/" + latest, headers=ALICE).is_success
    assert not unseen(BOB)
    assert mark("invalid").status_code == 422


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
    assert community.request("DELETE", post_url, headers=MASTER, json={"reason": "spam"}).status_code == 200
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


def new_thread(client, title="hello"):
    result = client.post(POSTS, headers=ALICE, json={"title": title, "body": "body", "category": "general"})
    assert result.status_code == 201
    return POSTS + "/" + result.json()["post_id"]


def test_private_marks_idempotence_and_author_edits(community):
    url = new_thread(community)
    for kind in ("like", "bookmark"):
        mark = url + "/marks/" + kind
        assert community.put(mark).status_code == 401
        for _ in range(2):
            assert community.put(mark, headers=BOB).json()["active"]
    saved = POSTS + "?scope=bookmarked"
    assert community.get(saved).status_code == 401
    assert community.get(saved, headers=ALICE).json()["total"] == 0
    result = community.get(saved, headers=BOB).json()["items"][0]
    assert result["bookmarked"] and result["liked"] and result["like_count"] == 1
    other = community.get(url).json()["post"]
    assert other["like_count"] == 1 and not other["liked"] and not other["bookmarked"]
    for who in (BOB, MASTER):
        assert community.put(url, json={"title": "change", "body": "edit"}, headers=who).status_code == 403
    assert community.put(url, json={"title": "hello", "body": "body"}, headers=ALICE).json()["edited_at"] is None
    edited = community.put(url, json={"title": "updated", "body": "new"}, headers=ALICE).json()
    assert edited["edited_at"]
    post = community.get(url, headers=ALICE).json()["post"]
    assert post["can_edit"] and post["title"] == "updated" and post["edited_at"] == edited["edited_at"]
    assert post["created_at"] == other["created_at"] and post["like_count"] == 1
    assert community.delete(url + "/marks/bookmark", headers=BOB).status_code == 200
    assert community.get(saved, headers=BOB).json()["total"] == 0
    assert community.delete(url, headers=ALICE).status_code == 200
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM community_post_marks").fetchone()[0] == 0


def test_nested_replies_auth_sort_paging_and_delete(community):
    url = new_thread(community)
    comments = url + "/comments"
    root = community.post(comments, json={"body": "hello"}, headers=BOB).json()["comment_id"]
    comment_url = comments + "/" + root
    assert community.post(comments, json={"body": "newest"}, headers=ALICE).status_code == 201
    other = new_thread(community)
    payload = {"body": "answer", "reply_to_id": root}
    assert community.post(other + "/comments", headers=ALICE, json=payload).status_code == 404
    assert community.put(other + "/comments/" + root + "/like", headers=BOB).status_code == 404
    reply = community.post(comments, headers=ALICE, json=payload).json()
    assert reply["root_id"] == root and reply["reply_to_handle"] == "bob" and reply["is_author"]
    target = comments + "/" + reply["comment_id"]
    for _ in range(2):
        assert community.put(comment_url + "/like", headers=ALICE).status_code == 200
        assert community.put(target + "/like", headers=BOB).status_code == 200
    child = community.post(comments, headers=BOB, json={"body": "thanks", "reply_to_id": reply["comment_id"]}).json()
    assert child["root_id"] == root and child["reply_to_handle"] == "alice"
    assert community.get(url + "?sort=latest").json()["comments"][0]["body"] == "newest"
    thread = community.get(url + "?sort=popular&comment_limit=1", headers=ALICE).json()
    assert thread["comments_total"] == 2 and thread["post"]["comment_count"] == 4
    assert thread["comments"][0]["reply_count"] == 2 and thread["comments"][0]["like_count"] == 1
    assert community.put(target, headers=BOB, json={"body": "update"}).status_code == 403
    assert community.put(target, headers=ALICE, json={"body": "update"}).json()["edited_at"]
    for i, body in enumerate(("update", "thanks")):
        page = community.get(comment_url + f"/replies?limit=1&offset={i}", headers=BOB)
        assert "secret-account-id" not in page.text
        assert page.json()["items"][0]["body"] == body and page.json()["total"] == 2
    assert community.delete(comment_url, headers=BOB).status_code == 200
    assert community.post(comments, headers=ALICE, json=payload).status_code == 404
    first = community.get(url).json()["comments"][0]
    assert first["deleted"] and not first["author_handle"] and not first["body"] and first["reply_count"] == 2
    assert community.delete(target, headers=ALICE).status_code == 200
    assert community.get(comment_url + "/replies").json()["items"][0]["reply_to_handle"] is None
    assert community.delete(comments + "/" + child["comment_id"], headers=BOB).status_code == 200
    assert community.get(url).json()["comments_total"] == 1


def test_media_validation_range_edit_and_cleanup(community, monkeypatch, tmp_path):
    from PIL import Image
    import subprocess
    from imageio_ffmpeg import get_ffmpeg_exe
    import json
    from problems_service import community_files as media

    payload = {"title": "files", "body": "body", "category": "general"}
    data = {"payload": json.dumps(payload)}
    attach = POSTS + "/with-files"
    valid = ("files", ("풀이.py", b"print(1)", "text/html"))
    assert community.post(attach, data=data, files=[valid]).status_code == 401
    for bad in ("fake.png", "bad.exe", "path/evil.txt", "bad.svg"):
        assert community.post(attach, data=data, files=[valid, ("files", (bad, b"fake"))], headers=ALICE).status_code == 422
    assert community.get(POSTS).json()["total"] == 0
    movie = tmp_path / "movie.mov"
    subprocess.run([get_ffmpeg_exe(), "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=size=2048x1152:rate=10", "-f", "lavfi", "-i", "sine",
                    "-t", "0.4", "-c:v", "libx264", "-c:a", "aac", str(movie)], check=True)
    video = movie.read_bytes()
    created = community.post(attach, data=data, files=[valid, ("files", ("test.mov", video))], headers=ALICE)
    assert created.status_code == 201, created.text
    post = created.json()
    url = POSTS + "/" + post["post_id"]
    links = ["/api/community/files/" + f["file_id"] for f in post["attachments"]]
    code = community.get(links[0])
    assert code.content == b"print(1)" and code.headers["content-disposition"].startswith("attachment")
    assert code.headers["x-content-type-options"] == "nosniff"
    part = community.get(links[1], headers={"Range": "bytes=0-11"})
    assert part.status_code == 206 and part.content[4:8] == b"ftyp" and part.headers["content-type"] == "video/mp4"
    converted = tmp_path / "output.mp4"
    converted.write_bytes(community.get(links[1]).content)
    info = subprocess.run([get_ffmpeg_exe(), "-i", str(converted), "-f", "null", "-"],
                          capture_output=True, check=True).stderr
    assert b"1920x1080" in info and b"Video: h264" in info and b"Audio: aac" in info
    image = tmp_path / "test.png"
    Image.new("RGBA", (4000, 2000), (100, 10, 20, 120)).save(image)
    comment = community.post(url + "/comments/with-files", data={"payload": '{"body":"pic"}'},
                             files=[("files", ("file.png", image.read_bytes()))], headers=BOB).json()
    item = community.get(url).json()["comments"][0]
    assert item["attachments"] == comment["attachments"]
    asset = item["attachments"][0]
    assert asset["mime"] == "image/webp" and asset["name"] == "file.webp"
    with Image.open(media.directory() / asset["file_id"]) as photo:
        assert photo.size == (2560, 1280) and photo.getpixel((0, 0))[3] == 120
    removed = {"remove_files": [item["attachments"][0]["file_id"]]}
    edit = {"title": "files", "body": "body"}
    assert community.put(url, json={**edit, **removed}, headers=ALICE).status_code == 409
    assert community.put(url, json={**edit, "remove_files": [post["attachments"][0]["file_id"]]}, headers=ALICE).status_code == 200
    assert community.get(links[0]).status_code == 404
    monkeypatch.setattr(media, "MAX_BYTES", 3)
    assert community.post(attach, data=data, files=[valid], headers=ALICE).status_code == 413
    assert community.request("DELETE", url, headers=MASTER, json={"reason": "spam"}).status_code == 200
    assert community.get(links[1]).status_code == 404
    assert list(media.directory().iterdir()) == []


def test_animated_images_rotation_and_attachment_replacement(community, tmp_path):
    from PIL import Image
    from problems_service import community_files as media
    import json

    url = new_thread(community)
    first = Image.new("RGB", (160, 90), "red")
    second = Image.new("RGB", first.size, "blue")
    animation = tmp_path / "animated.gif"
    first.save(animation, save_all=True, append_images=[second], loop=0, duration=[120, 180])
    photo = tmp_path / "camera.jpg"
    exif = Image.Exif()
    exif[274] = 6
    exif[271] = "private"
    first.save(photo, exif=exif)
    data = {"payload": json.dumps({"title": "media", "body": "edited"})}
    files = [("files", (f.name, f.read_bytes())) for f in (animation, photo)]
    assert community.put(url + "/with-files", headers=BOB, data=data, files=files).status_code == 403
    assert not list(media.directory().iterdir())
    assert community.put(url + "/with-files", headers=ALICE, data=data, files=files).status_code == 200
    animated, rotated = community.get(url).json()["post"]["attachments"]
    with Image.open(media.directory() / animated["file_id"]) as result:
        assert result.format == "WEBP" and result.n_frames == 2 and result.size == first.size
    with Image.open(media.directory() / rotated["file_id"]) as result:
        assert result.size == (90, 160) and not result.getexif()
    response = community.put(url + "/with-files", headers=ALICE, data=data, files=[("files", ("broken.mov", b"bad"))])
    assert response.status_code == 422
    assert len(list(media.directory().iterdir())) == 2
    assert community.get(url).json()["post"]["attachments"] == [animated, rotated]


def test_board_fetches_current_public_avatars_once_per_page(community, monkeypatch):
    from fastapi import HTTPException
    from problems_service import sso

    post = community.post(POSTS, json={"category": "general", "title": "Hello", "body": "Hello"}, headers=ALICE).json()
    url = POSTS + "/" + post["post_id"]
    comments = url + "/comments"
    root = community.post(comments, headers=BOB, json={"body": "Hi"}).json()["comment_id"]
    community.post(comments, headers=BOB, json={"body": "Again"})
    community.post(comments, headers=ALICE, json={"body": "Ok", "reply_to_id": root})
    community.post(POSTS, json={"category": "general", "title": "Next", "body": "Hi"}, headers=BOB)
    community.post(POSTS, json={"category": "general", "title": "Another", "body": "Hi"}, headers=ALICE)
    calls = []
    alice, bob = "alice-secret-account-id", "bob-secret-account-id"
    profiles = {alice: {"handle": "alice", "avatar_emoji": "🐧", "email": "private"},
                bob: {"handle": "bob", "avatar_url": "photo.webp"}}

    def lookup(action, payload):
        if action == "operator-badges":
            return {"badges": {}}
        assert action == "public-profiles"
        calls.append(payload["account_ids"])
        if not profiles:
            raise HTTPException(503)
        return {"profiles": profiles}

    monkeypatch.setattr(sso, "enabled", lambda: True)
    monkeypatch.setattr(sso, "call", lookup)
    response = community.get(url)
    assert calls == [[alice, bob]]
    assert "secret-account-id" not in response.text and "private" not in response.text
    assert response.json()["post"]["avatar_emoji"] == "🐧"
    assert [c["avatar_url"] for c in response.json()["comments"]] == ["photo.webp"] * 2
    calls.clear()
    listing = community.get(POSTS)
    assert calls == [[alice, bob]]
    assert "secret-account-id" not in listing.text and "private" not in listing.text
    items = listing.json()["items"]
    assert [item["avatar_url"] for item in items if item["author_handle"] == "bob"] == ["photo.webp"]
    assert [item["avatar_emoji"] for item in items if item["author_handle"] == "alice"] == ["🐧", "🐧"]
    profiles[alice]["avatar_emoji"] = "🚀"
    replies = comments + "/" + root + "/replies"
    assert community.get(replies).json()["items"][0]["avatar_emoji"] == "🚀"
    assert calls[-1] == [alice]
    profiles[bob]["handle"] = "new_handle"
    assert "avatar_url" not in community.get(url).json()["comments"][0]
    assert "avatar_url" not in community.get(POSTS).text
    profiles.clear()
    assert "avatar_emoji" not in community.get(url).json()["post"]
    assert "avatar_emoji" not in community.get(POSTS).json()["items"][0]


def test_guide_is_required_only_for_writing_and_is_per_account(community):
    path = "/api/community/guide"
    new = {"Authorization": "Bearer newcomer"}
    data = {"title": "example", "body": "example", "category": "general"}
    post = community.post(POSTS, json=data, headers=ALICE).json()
    url = POSTS + "/" + post["post_id"]
    assert community.get(path).status_code == 401
    assert not community.get(path, headers=new).json()["accepted"]
    for headers in ({}, new):
        assert community.get(POSTS, headers=headers).status_code == 200
        assert community.get(url, headers=headers).status_code == 200
    assert community.post(POSTS, json=data, headers=new).status_code == 403
    assert community.post(POSTS+"/with-files", headers=new).status_code == 403
    assert community.post(url+"/comments", json={"body":"hi"}, headers=new).status_code == 403
    assert community.put(url+"/marks/like", headers=new).status_code == 200
    assert community.put(path, headers=new, json={"version": 1, "accepted": False}).status_code == 422
    assert community.put(path, headers=new, json={"version": 0, "accepted": True}).status_code == 409
    assert community.put(path, headers=new, json={"version": 1, "accepted": True}).json()["accepted"]
    assert community.get(path, headers=new).json()["accepted"]
    assert community.post(url+"/comments", json={"body":"hi"}, headers=new).status_code == 201


def test_pin_permissions_order_filters_and_removal(community):
    data = {"title": "A", "category": "general", "body": "test", "pinned": True}
    assert community.post(POSTS, json=data, headers=BOB).status_code == 403
    a = community.post(POSTS, json=data, headers=MASTER).json()
    b = community.post(POSTS, json={**data, "title":"B"}, headers=MASTER).json()
    c = community.post(POSTS, json={**data, "title":"C", "pinned":False}, headers=BOB).json()
    def order(**params):
        return "".join(p["title"] for p in community.get(POSTS, params=params).json()["items"])
    def change(post, action, headers=MASTER):
        return community.put(POSTS+"/"+post["post_id"]+"/pin", json={"action": action}, headers=headers).status_code
    assert order() == "BAC" and not b["can_move_up"] and b["can_move_down"]
    assert order(q="C") == "C" and order(limit=1, offset=1) == "A"
    assert change(c, "pin", BOB) == change(b, "down", ALICE) == change(a, "unpin", ALICE) == 403
    assert change(b, "down") == 200 and order() == "ABC"
    assert change(b, "up") == 200 and order() == "BAC"
    assert change(c, "pin") == 200 and order() == "CBA"
    assert change(b, "unpin") == 200 and order() == "CAB"
    assert community.delete(POSTS+"/"+c["post_id"], headers=BOB).status_code == 200
    assert order() == "AB" and not community.get(POSTS).json()["items"][0]["can_move_up"]


STAFF = {"Authorization": "Bearer staff"}
RESTRICTIONS = "/api/community/posting-restrictions"


def test_question_status_is_moderated_and_visible_on_the_list_and_thread(community):
    question = {"category": "question", "question_type": "judge_error", "title": "채점", "body": "내용"}
    assert community.post(POSTS, headers=ALICE, json={**question, "question_status": "resolved"}).status_code == 422
    post = community.post(POSTS, headers=ALICE, json=question).json()
    assert post["question_status"] is None
    url = POSTS + "/" + post["post_id"]
    endpoint = url + "/question-status"
    update = {"question_status": "in_progress"}
    assert community.put(endpoint, json=update).status_code == 401
    for viewer in (ALICE, BOB, {"Authorization": "Bearer quota"}):
        assert community.put(endpoint, headers=viewer, json=update).status_code == 403
    for invalid in ({}, {"question_status": "other"}, {**update, "hidden": True}):
        assert community.put(endpoint, headers=STAFF, json=invalid).status_code == 422
    assert community.put(POSTS + "/" + "f" * 32 + "/question-status", headers=STAFF, json=update).status_code == 404
    assert community.put(endpoint, headers=STAFF, json={**update, "question_credit": "data"}).status_code == 422
    assert community.get(url).json()["post"]["question_status"] is None
    for operator, status in ((STAFF, "in_progress"), (MASTER, "resolved"), (STAFF, "in_progress"), (STAFF, None)):
        payload = {"question_status": status}
        result = community.put(endpoint, headers=operator, json=payload)
        assert result.status_code == 200 and result.json() == payload
        listing = community.get(POSTS, params={"category": "question"}).json()["items"]
        assert listing[0]["question_status"] == status
        detail = community.get(url).json()["post"]
        assert detail["question_status"] == status
        assert detail["question_type"] == "judge_error" and detail["edited_at"] is None
        assert not detail.get("can_moderate")

    general = community.post(POSTS, headers=ALICE, json={"category": "general", "title": "글", "body": "글"}).json()
    general_url = POSTS + "/" + general["post_id"] + "/question-status"
    assert community.put(general_url, headers=MASTER, json=update).status_code == 422


def test_staff_only_hidden_posts_and_attachments(community):
    import json

    payload = {"category": "general", "title": "Hidden", "body": "body"}
    post = community.post(POSTS + "/with-files", headers=ALICE, data={"payload": json.dumps(payload)},
                          files={"files": ("answer.py", b"print(1)")}).json()
    path = POSTS + "/" + post["post_id"]
    url = "/api/community/files/" + post["attachments"][0]["file_id"]
    assert community.post(path + "/comments", headers=BOB, json={"body": "answer"}).is_success
    for headers in (ALICE, BOB):
        assert community.put(path + "/visibility", json={"hidden": True}, headers=headers).status_code == 403
    assert community.put(path + "/visibility", json={"hidden": True, "reason": "spam"}, headers=STAFF).is_success
    for headers in ({}, ALICE, BOB):
        assert community.get(POSTS, headers=headers, params={"q": "Hidden"}).json()["total"] == 0
        assert community.get(POSTS + "?scope=hidden", headers=headers).status_code == 403
        assert community.get(path, headers=headers).status_code == 404
        assert community.get(url, headers=headers).status_code == 404
    assert community.get(POSTS + "?scope=mine", headers=ALICE).json()["total"] == 0
    assert not community.get("/api/community/unseen", headers=BOB).json()["unseen"]
    assert not community.get("/api/community/unseen").json()["post_ids"]
    assert community.post(path + "/comments", headers=BOB, json={"body": "test"}).status_code == 404
    assert community.delete(path, headers=ALICE).status_code == 404
    for headers in (STAFF, MASTER):
        item = community.get(POSTS + "?scope=hidden", headers=headers).json()["items"][0]
        assert item["can_moderate"] and item["can_delete"] and item["hidden"]
        assert community.get(url, headers=headers).content == b"print(1)"
        assert community.get(path, headers=headers).json()["comments_total"] == 1
    assert community.put(path + "/visibility", json={"hidden": False}, headers=STAFF).is_success
    assert community.get(path).is_success and community.get(url).is_success
    assert community.get("/api/community/unseen", headers=BOB).json()["unseen"]
    assert community.request("DELETE", path, headers=STAFF, json={"reason": "spam"}).is_success
    assert community.get(path, headers=STAFF).status_code == 404


def test_posting_restrictions_survive_post_deletion_and_allow_comments(community, monkeypatch):
    from problems_service import sso

    payload = {"category": "general", "title": "Title", "body": "body"}
    post_id = community.post(POSTS, headers=ALICE, json=payload).json()["post_id"]
    path = POSTS + "/" + post_id
    body = {"handle": "alice", "post_id": post_id}
    assert community.get(RESTRICTIONS, headers=BOB).status_code == 403
    assert community.post(RESTRICTIONS, headers=BOB, json=body).status_code == 403
    assert community.post(RESTRICTIONS, headers=STAFF, json={**body, "handle": "bob"}).status_code == 409
    assert community.post(RESTRICTIONS, headers=STAFF, json=body).is_success
    assert community.get("/api/community/guide", headers=ALICE).json()["posting_restricted"]
    assert community.post(POSTS, headers=ALICE, json=payload).status_code == 403
    assert community.put(path, headers=ALICE, json={"title": "Edit", "body": "test"}).status_code == 403
    assert community.post(path + "/comments", headers=ALICE, json={"body": "ok"}).is_success
    assert community.request("DELETE", path, headers=STAFF, json={"reason": "spam"}).is_success
    assert community.post(POSTS, headers=ALICE, json=payload).status_code == 403

    def lookup(action, data):
        assert action == "public-profiles/by-handle"
        return {"handle": data["handle"], "account_id": data["handle"] + "-secret-account-id"}

    monkeypatch.setattr(sso, "call", lookup)
    assert community.post(RESTRICTIONS, headers=STAFF, json={"handle": "staff"}).status_code == 409
    assert community.post(RESTRICTIONS, headers=MASTER, json={"handle": "alice"}).is_success
    [item] = community.get(RESTRICTIONS, headers=STAFF).json()["items"]
    assert item["handle"] == "alice" and "secret-account-id" not in str(item)
    remove = RESTRICTIONS + "/" + item["restriction_id"]
    assert community.delete(remove, headers=BOB).status_code == 403
    assert community.delete(remove, headers=STAFF).is_success
    assert community.post(POSTS, headers=ALICE, json=payload).is_success


def test_comment_moderation_filters_threads_replies_actions_and_files(community):
    url = new_thread(community)
    comments = url + "/comments"
    root = community.post(comments, headers=ALICE, json={"body": "first"}).json()["comment_id"]
    root_url = comments + "/" + root
    reply = community.post(comments + "/with-files", headers=BOB,
                           data={"payload": json.dumps({"body": "private", "reply_to_id": root})},
                           files={"files": ("answer.py", b"print(1)")}).json()
    file = "/api/community/files/" + reply["attachments"][0]["file_id"]
    target = comments + "/" + reply["comment_id"]
    community.post(comments, headers=ALICE, json={"body": "ok", "reply_to_id": reply["comment_id"]})
    assert community.put(target + "/visibility", headers=ALICE, json={"hidden": True}).status_code == 403
    assert community.delete(target, headers=ALICE).status_code == 403
    assert community.put(target + "/visibility", headers=STAFF, json={"hidden": True, "reason": "spam"}).is_success
    for viewer in ({}, ALICE, BOB):
        thread = community.get(url, headers=viewer).json()
        assert thread["post"]["comment_count"] == 2 and thread["comments"][0]["reply_count"] == 1
        assert "can_moderate" not in thread["comments"][0]
        page = community.get(root_url + "/replies?limit=1", headers=viewer).json()
        assert page["total"] == 1 and page["items"][0]["reply_to_handle"] is None
        assert community.get(file, headers=viewer).status_code == 404
    assert community.get(POSTS + "?scope=commented", headers=BOB).json()["items"] == []
    assert community.put(target + "/like", headers=BOB).status_code == 404
    assert community.delete(target, headers=BOB).status_code == 404
    assert community.put(target, headers=BOB, json={"body": "new"}).status_code == 404
    assert community.post(comments, headers=BOB, json={"body": "reply", "reply_to_id": reply["comment_id"]}).status_code == 404
    for viewer in (STAFF, MASTER):
        item = community.get(root_url + "/replies", headers=viewer).json()["items"][0]
        assert item["hidden"] and item["can_delete"] and item["can_moderate"] and not item["can_edit"]
        assert community.get(file, headers=viewer).content == b"print(1)"
    assert community.put(root_url + "/visibility", headers=STAFF, json={"hidden": True, "reason": "spam"}).is_success
    assert community.get(root_url + "/replies").status_code == 404
    assert community.get(url).json()["comments_total"] == 0
    assert community.get(POSTS).json()["items"][0]["comment_count"] == 0
    assert community.put(root_url + "/visibility", headers=STAFF, json={"hidden": False}).is_success
    assert community.get(root_url + "/replies").json()["total"] == 1
    assert community.put(target + "/visibility", headers=STAFF, json={"hidden": False}).is_success
    assert community.get(file).content == b"print(1)"
    assert community.put(root_url + "/visibility", headers=STAFF, json={"hidden": True, "reason": "spam"}).is_success
    assert community.get(file).status_code == 404
    assert community.request("DELETE", root_url, headers=STAFF, json={"reason": "spam"}).is_success
    assert community.get(url).json()["comments_total"] == 0
    assert community.get(file).status_code == 404
    assert community.request("DELETE", target, headers=STAFF, json={"reason": "spam"}).is_success
    assert community.get(file, headers=STAFF).status_code == 404


def test_staff_can_restrict_reply_author_and_release_after_deletion(community):
    url = new_thread(community)
    comments = url + "/comments"
    root = community.post(comments, headers=ALICE, json={"body": "first"}).json()["comment_id"]
    payload = {"body": "hi", "reply_to_id": root}
    reply = community.post(comments, headers=BOB, json=payload).json()["comment_id"]
    data = {"handle": "bob", "post_id": url.split("/")[-1], "comment_id": reply}
    assert community.post(RESTRICTIONS, headers=ALICE, json=data).status_code == 403
    assert community.post(RESTRICTIONS, headers=STAFF, json={**data, "handle": "alice"}).status_code == 409
    other = new_thread(community, "other")
    wrong = {**data, "post_id": other.split("/")[-1]}
    assert community.post(RESTRICTIONS, headers=STAFF, json=wrong).status_code == 404
    for _ in range(2):
        assert community.post(RESTRICTIONS, headers=STAFF, json=data).is_success
    [restriction] = community.get(RESTRICTIONS, headers=MASTER).json()["items"]
    assert restriction["comments"] and restriction["handle"] == "bob"
    assert community.get("/api/community/guide", headers=BOB).json()["comments_restricted"]
    assert community.post(POSTS, headers=BOB, json={"title": "hi", "category": "general", "body": "ok"}).status_code == 403
    assert community.post(other + "/comments", headers=BOB, json={"body": "ok"}).status_code == 403
    assert community.put(comments + "/" + reply, headers=BOB, json={"body": "ok"}).status_code == 403
    assert community.request("DELETE", comments + "/" + reply, headers=STAFF, json={"reason": "spam"}).is_success
    assert community.post(comments, headers=BOB, json=payload).status_code == 403
    assert community.post(comments, headers=ALICE, json=payload).is_success
    assert community.delete(RESTRICTIONS + "/" + restriction["restriction_id"], headers=STAFF).is_success
    assert community.post(comments, headers=BOB, json=payload).is_success


def test_member_reports_and_manual_admin_review(community, monkeypatch):
    from pydantic import SecretStr
    from problems_service import core_admin, sso

    key = "dedicated-report-bridge-secret-fixture"
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(key))
    monkeypatch.setattr(sso, "public_profiles", lambda ids: {"operator": {"handle": "staff"}})
    admin = {"Authorization": "Bearer " + key, "X-Core-Admin-Actor": "operator"}
    community.app.include_router(core_admin.router, prefix="/api")
    queue = "/api/internal/core-admin/community-reports"
    url = new_thread(community)
    submit, comments = url + "/reports", url + "/comments"
    root = community.post(comments, headers=BOB, json={"body": "first"}).json()["comment_id"]
    target = community.post(comments, headers=ALICE, json={"body": "second", "reply_to_id": root}).json()["comment_id"]
    reason = {"reason": "private reason"}
    assert community.post(submit, json=reason).status_code == 401
    assert community.post(submit, json=reason, headers=ALICE).status_code == 409
    for bad in (" ", "x"*501):
        assert community.post(submit, json={"reason": bad}, headers=BOB).status_code == 422
    wrong = new_thread(community)
    assert community.post(wrong + "/reports", json={**reason, "comment_id": target}, headers=BOB).status_code == 404
    for _ in range(2):
        assert community.post(submit, json=reason, headers=BOB).is_success
        assert community.post(submit, json={**reason, "comment_id": target}, headers=BOB).is_success
        assert community.post(submit, json={**reason, "comment_id": root}, headers=ALICE).is_success
    assert community.get(url, headers=BOB).json()["post"]["has_reported"]
    assert not community.get(url, headers=ALICE).json()["post"]["has_reported"]
    assert "private reason" not in community.get(url, headers=STAFF).text
    assert community.get(queue, headers=STAFF).status_code == 401
    assert community.put(comments + "/" + target, headers=ALICE, json={"body": "changed"}).is_success
    result = community.get(queue, headers=admin)
    assert result.json()["data"]["total"] == 3
    assert "secret-account-id" not in result.text
    reports = {r["kind"]: r for r in result.json()["data"]["items"]}
    assert reports["reply"]["body"] == "second"
    assert reports["post"]["reason"] == "private reason"
    assert len(community.get(queue + "?offset=1&limit=1", headers=admin).json()["data"]["items"]) == 1
    post = queue + "/" + reports["post"]["report_id"]
    dismiss = {"status": "dismissed", "note": "acceptable"}
    assert community.post(post, headers=admin, json={**dismiss, "hide": True}).status_code == 422
    assert community.post(post, headers=admin, json=dismiss).is_success
    assert community.post(post, headers=admin, json={"status": "sanctioned", "hide": True}).status_code == 409
    assert community.get(url).is_success
    [reviewed] = community.get(queue + "?status=dismissed", headers=admin).json()["data"]["items"]
    assert reviewed["note"] == "acceptable" and reviewed["reviewer_handle"] == "staff" and reviewed["reviewed_at"]
    review = queue + "/" + reports["reply"]["report_id"]
    actions = {"status": "sanctioned", "hide": True, "restrict": True, "notice_reason": "repeat post",
               "note": "staff only"}
    assert community.post(review, headers=admin, json={"status": "sanctioned", "hide": True}).status_code == 422
    assert community.post(review, headers=STAFF, json=actions).status_code == 401
    assert community.post(review, headers={**admin, "X-Core-Admin-Actor": "alice-secret-account-id"},
                          json=actions).status_code == 409
    assert community.get(url).json()["post"]["comment_count"] == 2
    assert community.post(review, headers=admin, json=actions).is_success
    with connect() as db:
        notices = db.execute("""SELECT e.recipient, m.subject, m.reason FROM inbox_events e
            JOIN inbox_moderation m ON m.event_id=e.id WHERE e.kind='reply_hidden'""").fetchall()
        assert [tuple(r) for r in notices] == [("alice-secret-account-id", "changed", "repeat post")]
    assert community.get(url).json()["post"]["comment_count"] == 1
    assert community.post(submit, json={**reason, "comment_id": target}, headers=BOB).status_code == 404
    assert community.post(comments, headers=ALICE, json={"body": "again"}).status_code == 403
    assert community.post(comments, headers=BOB, json={"body": "ok"}).is_success
    assert community.request("DELETE", comments + "/" + root, headers=STAFF, json={"reason": "spam"}).is_success
    manual = queue + "/" + reports["comment"]["report_id"]
    assert community.post(manual, headers=admin, json=actions).status_code == 409
    assert community.post(manual, headers=admin, json={"status": "sanctioned", "note": "deleted manually"}).is_success
    assert community.get(queue, headers=admin).json()["data"]["total"] == 0


def test_other_service_operators_cannot_use_community_management(community):
    from problems_service.identity_routes import router as identity
    community.app.include_router(identity, prefix="/api")
    quota = {"Authorization": "Bearer quota"}
    for viewer in (STAFF, MASTER, quota, ALICE):
        result = community.get("/api/auth/general/problems-id", headers=viewer).json()["data"]
        assert result["can_manage_community"] == (viewer in (STAFF, MASTER))
        assert "permissions" not in result
    url = new_thread(community)
    comments = url + "/comments"
    root = community.post(comments, headers=BOB, json={"body": "hidden"}).json()["comment_id"]
    target = comments + "/" + root
    for entry in (url, target):
        assert community.delete(entry, headers=quota).status_code == 403
        assert community.put(entry + "/visibility", headers=quota, json={"hidden": True}).status_code == 403
    assert community.get(POSTS + "?scope=hidden", headers=quota).status_code == 403
    assert community.get(RESTRICTIONS, headers=quota).status_code == 403
    assert community.post(RESTRICTIONS, headers=quota, json={"handle": "bob"}).status_code == 403
    assert community.delete(RESTRICTIONS + "/" + "0"*32, headers=quota).status_code == 403
    community.post(comments, headers=ALICE, json={"body": "reply", "reply_to_id": root})
    reply = community.post(comments, headers=BOB, json={"body": "last", "reply_to_id": root}).json()
    community.post(comments, headers=ALICE, json={"body": "newer"})
    position = comments + "/" + reply["comment_id"] + "/position"
    assert community.get(position, headers=quota).status_code == 403
    assert community.get(position, headers=STAFF).json() == {"root_id": root, "comment_index": 1, "reply_index": 1}
    assert community.put(target + "/visibility", headers=STAFF, json={"hidden": True, "reason": "spam"}).is_success
    assert community.get(url, headers=quota).json()["post"]["comment_count"] == 1
    assert community.put(url + "/visibility", headers=STAFF, json={"hidden": True, "reason": "spam"}).is_success
    assert community.get(url, headers=quota).status_code == 404


def test_moderation_inbox_persists_for_offline_author(community, monkeypatch):
    from pydantic import SecretStr
    from problems_service import inbox
    from test_inbox import call
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr("i"*40))
    community.app.include_router(inbox.router, prefix="/api")
    url = new_thread(community, "Original title")
    assert len(community.get(url, headers=STAFF).json()["reason_templates"]) >= 4
    assert "reason_templates" not in community.get(url, headers=BOB).json()
    visibility = url + "/visibility"
    for reason in [" ", "x"*301]:
        assert community.put(visibility, headers=STAFF, json={"hidden": True, "reason": reason}).status_code == 422
    assert community.delete(url, headers=STAFF).status_code == 422
    assert community.get(url, headers=ALICE).is_success
    for _ in range(2):
        assert community.put(visibility, headers=STAFF, json={"hidden": True, "reason": "  spam  "}).is_success
    assert community.get(url, headers=ALICE).status_code == 404
    assert community.request("DELETE", url, headers=MASTER, json={"reason": "duplicate"}).is_success
    assert community.get(url, headers=MASTER).status_code == 404
    with connect() as db:
        db.execute("UPDATE inbox_events SET created_at=created_at-86400")
    init_db()
    author = "alice-secret-account-id"
    data = call(community, author).json()
    assert data["total_count"] == data["unread_count"] == 2
    assert {item["type"]: item["reason"] for item in data["items"]} == {
        "post_hidden": "spam", "post_deleted": "duplicate"}
    for item in data["items"]:
        assert item["body"] == "Original title" and item["href"] == "/problems/community"
        assert "secret-account-id" not in str(item)
    key = data["items"][0]["id"]
    other = "bob-secret-account-id"
    assert not call(community, other).json()["items"]
    assert call(community, other, "read", key).status_code == 404
    assert call(community, author, "read", key).is_success
    assert call(community, author).json()["unread_count"] == 1
    with connect() as db:
        db.execute("UPDATE inbox_events SET created_at=created_at-?", (inbox.RETENTION,))
    init_db()
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM inbox_moderation").fetchone()[0] == 0


def test_comment_moderation_and_no_notice_for_self_or_restore(community):
    url = new_thread(community)
    path = url + "/comments"
    comment = community.post(path, headers=BOB, json={"body": "comment"}).json()
    entry = path + "/" + comment["comment_id"]
    assert community.put(entry + "/visibility", headers=STAFF, json={"hidden": True, "reason": "spam"}).is_success
    assert community.put(entry + "/visibility", headers=STAFF, json={"hidden": False}).is_success
    assert community.delete(entry, headers=STAFF).status_code == 422
    assert community.request("DELETE", entry, headers=STAFF, json={"reason": "duplicate"}).is_success
    assert community.delete(url, headers=ALICE).is_success
    with connect() as db:
        rows = db.execute("SELECT kind,recipient FROM inbox_events").fetchall()
    assert {tuple(row) for row in rows} == {
        ("comment_hidden", "bob-secret-account-id"), ("comment_deleted", "bob-secret-account-id")}


def test_publication_guard_uses_authenticated_author_and_protects_attachments(community, monkeypatch):
    from problems_service import sso
    from fastapi import HTTPException

    url = new_thread(community)
    seen = []

    def call(action, body):
        if action == "access-token/introspect":
            return {"account_id": "alice-secret-account-id", "handle": "alice"}
        if action == "operator-badges":
            return {"badges": {}}
        if action == "public-profiles":
            return {"profiles": {}}
        assert action == "protection"
        seen.append(body)
        if body.get("token") != "verified":
            raise HTTPException(403, {"code": "verification_required", "details": {"action": body["action"]}})
        return {"allowed": True}

    monkeypatch.setattr(sso, "enabled", lambda: True)
    monkeypatch.setattr(sso, "call", call)
    body = {"body": "Private raw COMMENT"}
    comments = url + "/comments"
    first = community.post(comments, headers=ALICE, json=body)
    assert first.status_code == 403, first.text
    assert first.json()["detail"]["code"] == "verification_required"
    assert seen[0]["account_id"] == "alice-secret-account-id"
    assert "Private" not in str(seen)
    blocked = community.post(comments + "/with-files", headers=ALICE,
                             data={"payload": json.dumps({"body":" private  raw comment "})},
                             files={"files": ("file.png", b"unreadable", "image/png")})
    assert blocked.status_code == 403
    assert len(seen[0]["fingerprint"]) == 64 and seen[0]["fingerprint"] == seen[1]["fingerprint"]
    assert community.get(url).json()["comments_total"] == 0
    assert community.post(comments, headers={**ALICE, "X-ZOJ-Verification": "verified"}, json=body).status_code == 201
    assert community.get(url).json()["comments_total"] == 1
    assert community.post(url + "/reports", headers=ALICE, json={"reason": "신고"}).status_code == 403
    assert seen[-1]["action"] == "report"
