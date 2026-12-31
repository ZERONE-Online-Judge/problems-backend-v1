"""Use an in-memory judge partner. No solved.ac requests leave these tests."""
import base64
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr

from problems_service import solved_ac as links, solved_provider as provider, solved_sync as sync, sso
from problems_service.config import settings
from problems_service.db import connect
from problems_service.user_rating import account_tiers
from test_practice_filters import insert
from test_revisions import problem
from test_submission_sharing import another_problem, headers, sharing


from solved_fixture import FakePartner


@pytest.fixture
def enabled(sharing, monkeypatch):
    fake = FakePartner()
    monkeypatch.setattr(settings, "solved_problem_ids", "all")
    monkeypatch.setattr(settings, "solved_enabled", True)
    monkeypatch.setattr(settings, "solved_judge_id", "zoj")
    monkeypatch.setattr(settings, "solved_client_id", "test-client")
    monkeypatch.setattr(settings, "solved_client_secret", SecretStr("test-secret"))
    monkeypatch.setattr(httpx, "request", fake.respond)
    links.initialize()
    return sharing[0], fake


def begin(client, owner="author"):
    start = client.post("/api/solved-ac/start", headers=headers(owner), json={"accepted": True, "version": links.CONSENT})
    assert "no-store" in start.headers["cache-control"]
    value = start.json()
    parsed = urlsplit(value["url"])
    params = parse_qs(parsed.query)
    assert parsed.netloc == "solved.ac" and parsed.path == "/oauth/authorize"
    assert params["scope"] == ["judge.link"] and params["code_challenge_method"] == ["S256"]
    assert params["redirect_uri"] == ["https://sso.zoj.kr/account/solved-ac"]
    assert params["code_challenge"] == [base64.urlsafe_b64encode(
        hashlib.sha256(value["verifier"].encode()).digest()).decode().rstrip("=")]
    return {"state": params["state"][0], "code": "test-code", "verifier": value["verifier"]}


def finish(client, owner="author", data=None):
    return client.post("/api/solved-ac/complete", headers=headers(owner), json=data or begin(client, owner))


def test_credentials_absent_is_a_hard_stop(sharing, monkeypatch):
    client, _ = sharing
    monkeypatch.setattr(settings, "solved_enabled", True)
    assert not provider.enabled()
    assert client.get("/api/solved-ac").status_code == 401
    assert client.get("/api/solved-ac", headers=headers("author")).json() == {"phase": "disabled"}
    assert client.post("/api/solved-ac/start", headers=headers("author"),
                       json={"accepted": True, "version": links.CONSENT}).status_code == 503
    assert not (settings.data_dir / "solved-ac.sqlite3").exists()


def test_single_use_state_consent_same_account_browser_and_unique_identity(enabled):
    client, fake = enabled
    for version, accepted in ((links.CONSENT, False), (1, True)):
        assert client.post("/api/solved-ac/start", headers=headers("author"),
                           json={"accepted": accepted, "version": version}).status_code == 400
    expired = begin(client)
    with links.store() as db:
        db.execute("UPDATE grants SET expires=0")
    assert finish(client, data=expired).status_code == 400
    grant = begin(client)
    assert finish(client, "reader", grant).status_code == 400
    assert finish(client, data=dict(grant, verifier="b"*86)).status_code == 400
    assert not fake.calls
    result = finish(client, data=grant)
    assert result.json()["phase"] == "active"
    assert fake.calls[0][1]["code_verifier"] == grant["verifier"]
    assert finish(client, data=grant).status_code == 400
    assert finish(client, "reader").status_code == 409
    assert len(fake.keys) == 1
    stored = (settings.data_dir / "solved-ac.sqlite3").read_bytes()
    for value in [*grant.values(), "test-access", "test-secret"]:
        assert value.encode() not in stored and value not in result.text


def test_missing_permission_and_rate_limits_never_publish(enabled, monkeypatch):
    client, fake = enabled
    fake.scope = "profile"
    assert finish(client).status_code == 502
    assert not fake.keys
    monkeypatch.setattr(httpx, "request", lambda *a, **kw: httpx.Response(429, headers={"retry-after": "125"}))
    with pytest.raises(provider.Unavailable) as err:
        provider.request("me")
    assert err.value.retry_after == 125


def test_historical_best_new_result_rejudge_retry_and_unpublish(enabled):
    client, fake = enabled
    for i in range(2, 6):
        another_problem(i)
    with connect() as db:
        db.execute("""UPDATE publications SET document=json_set(document, '$.translations.en.title', 'EN'),
                      judge_spec=json_set(judge_spec,'$.subtasks',json('[]')) WHERE id=2""")
        for identifier, score in (("low", 25), ("best", 75)):
            insert(db, identifier, status="time_limit_exceeded", source="NEVER EXPORTED")
            db.execute("UPDATE submissions SET score=? WHERE id=?", (score, identifier))
        insert(db, "second", 2)
        insert(db, "private", 3)
        insert(db, "error", 4, status="compile_error")
        insert(db, "someone", 5, "reader")
        db.execute("UPDATE publications SET status='pending' WHERE id=3")
    sync.tick(0)
    assert not fake.batches
    public = fake.catalogs[0][0]
    assert [p["number"] for p in public] == [1, 2, 4, 5]
    assert {t["language"]: t["title"] for t in public[1]["titles"]} == {"ko": "Original", "en": "EN"}
    assert public[1]["fullScore"] == 1 and public[0]["fullScore"] == 100
    assert finish(client).status_code == 200
    sync.tick(0)
    assert fake.batches == [[(1, 75), (2, 1)]]
    sync.reconcile("author")
    assert len(fake.batches) == 1
    with connect() as db:
        db.execute("UPDATE submissions SET status='judging' WHERE id='best'")
    sync.reconcile("author")
    assert len(fake.batches) == 1
    with connect() as db:
        db.execute("UPDATE submissions SET status='wrong_answer',score=0 WHERE id='best'")
        insert(db, "new", 4)
    fake.fail = True
    with pytest.raises(provider.Unavailable):
        sync.reconcile("author")
    links.initialize()
    fake.fail = False
    sync.reconcile("author")
    assert fake.batches[-1] == [(1, 25), (4, 100)]
    with connect() as db:
        db.execute("UPDATE publications SET status='rejected' WHERE id=2")
        db.execute("UPDATE publications SET title='Updated' WHERE id=4")
    sync.sync_catalog()
    assert fake.catalogs[-2][1] == ["2"] and fake.catalogs[-1][0][0]["titles"][0]["title"] == "Updated"
    assert links.status("author")["sent"] == 2
    assert "NEVER EXPORTED" not in str((fake.catalogs, fake.batches))


def test_linking_preserves_local_badges_and_removes_partner_rank_on_detach(enabled, monkeypatch):
    client, fake = enabled
    monkeypatch.setattr(sso, "call", lambda a, b: {"account_id": "author", "handle": "author"})
    with connect() as db:
        insert(db, "original")
    sync.sync_catalog()
    local = account_tiers(["reader", "author"])
    before = client.get("/api/public/profiles/author").json()
    assert finish(client).status_code == 200
    sync.reconcile("author")
    profile = client.get("/api/public/profiles/author").json()
    assert profile["rating"] == before["rating"] and profile["solved_ac"]["score"] == 1145
    assert account_tiers(["reader", "author"]) == local
    assert profile["zoj_rank"] == before["zoj_rank"] == 1
    assert profile["solved_ac_rank"] == 1 and before["solved_ac_rank"] is None
    assert client.delete("/api/solved-ac", headers=headers("author")).json()["phase"] == "removing"
    assert client.get("/api/public/profiles/author").json() == before
    assert account_tiers(["reader", "author"]) == local
    fake.fail = True
    sync.tick(0)
    assert links.status("author")["retrying"] and not links.status("author")["sent"]
    fake.fail = False
    sync.reconcile("author")
    assert links.status("author") == {"phase": "local"} and not fake.keys


def test_duplicate_identity_keeps_first_account_and_local_tier(enabled):
    from problems_service.user_rating import account_badges

    client, fake = enabled
    assert finish(client).status_code == 200
    first = links.status("author")
    assert first["phase"] == "active"
    blocked = finish(client, owner="reader")
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == links.CONFLICTS["USER_HAS_ACCOUNT"]
    assert links.status("reader") == {"phase": "local"}
    assert links.status("author") == first
    assert links.login_owner(fake.remote_id) == "author"
    badges = account_badges(["reader", "author"])
    assert badges["author"] == {"user_tier": "미배정"}
    assert links.public_profile("author")["solved_ac"]["tier"] == "골드 III"
    assert badges["reader"] == {"user_tier": "미배정"}


def test_remote_rename_then_reassignment_stops_all_writes(enabled):
    client, fake = enabled
    finish(client)
    fake.handle = "new_handle"
    with links.store() as db:
        db.execute("UPDATE links SET checked=0")
    assert not links.public_ratings(["author"])
    sync.reconcile("author")
    assert links.status("author")["solved_ac"]["handle"] == "new_handle"
    fake.remote_id = 100
    with connect() as db:
        insert(db, "first")
    sync.sync_catalog()
    sync.reconcile("author")
    assert not fake.batches and not links.public_ratings(["author"])
    assert links.status("author") == {"phase": "local"}


def test_unconfirmed_grant_never_sends_scores(enabled, monkeypatch):
    client, fake = enabled
    monkeypatch.setattr(provider, "attach", lambda *_: None)
    assert finish(client).json()["phase"] == "checking"
    with connect() as db:
        insert(db, "first")
    sync.sync_catalog()
    with links.store() as db:
        db.execute("UPDATE links SET linked=?", (int(time.time()) - 150,))
    sync.reconcile("author")
    assert not fake.batches and links.status("author") == {"phase": "local"}


def test_priority_after_judging_and_repair_after_missed_notification(enabled):
    from problems_service import submissions
    client, fake = enabled
    finish(client)
    with connect() as db:
        insert(db, "waiting", status="judging")
        row = db.execute("SELECT * FROM submissions WHERE id='waiting'").fetchone()
    due, _ = sync.tick(0)
    assert not fake.batches
    submissions.update_job(dict(row), {"status": "accepted", "score": 100})
    sync.tick(due)
    assert fake.batches == [[(1, 100)]]
    with connect() as db:
        db.execute("UPDATE submissions SET score=0, status='wrong_answer'")
    with links.store() as db:
        db.execute("UPDATE links SET due=0")
    sync.tick(due)
    assert fake.batches[-1] == [(1, 0)]


def test_batched_backfill_retry_and_snapshot(enabled, monkeypatch):
    client, fake = enabled
    monkeypatch.setattr(sync, "BATCH", 2)
    for i in range(2, 6):
        another_problem(i)
    with connect() as db:
        for i in range(1, 6):
            insert(db, str(i), i)
    finish(client)
    assert sync.sync_catalog()
    assert sync.sync_catalog()
    assert not sync.sync_catalog()
    for _ in range(4):
        sync.reconcile("author")
    assert links.status("author")["sent"] == 5
    assert [len(rows) for rows in fake.batches] == [2, 2, 1]
    assert [item[0] for batch in fake.batches for item in batch] == list(range(1, 6))
    with links.store() as db:
        db.execute("UPDATE links SET audited=0")
    next(iter(fake.records.values())).pop("4")
    sync.reconcile("author")
    assert fake.batches[-1] == [(4, 100)]


def test_remote_unlink_and_stale_rating_do_not_change_local_identity(enabled):
    client, fake = enabled
    local = account_tiers(["author"])
    finish(client)
    with links.store() as db:
        db.execute("UPDATE links SET checked=1")
    assert account_tiers(["author"]) == local
    fake.keys.clear()
    sync.reconcile("author")
    assert links.status("author") == {"phase": "local"}
    assert account_tiers(["author"]) == local
    assert not fake.batches


def test_partial_score_keeps_its_original_scale_until_rejudged(enabled):
    client, fake = enabled
    finish(client)
    with connect() as db:
        insert(db, "partial", status="wrong_answer")
        db.execute("UPDATE submissions SET score=75")
        db.execute("""UPDATE publications SET judge_spec=json_set(judge_spec, '$.subtasks[0].points', 50)""")
    sync.tick(0)
    assert not fake.batches and links.status("author")["synced"] is None
    with connect() as db:
        db.execute("UPDATE submissions SET status='accepted'")
    sync.reconcile("author")
    assert fake.batches[-1] == [(1, 50)]


def test_worker_obeys_provider_retry_after(enabled, monkeypatch):
    client, fake = enabled
    finish(client)
    with connect() as db:
        insert(db, "new")
    sync.sync_catalog()
    def throttle(*args):
        raise provider.Unavailable(120, rate_limited=True)
    monkeypatch.setattr(provider, "write", throttle)
    sync_due = time.time()+90
    with pytest.raises(provider.Unavailable):
        sync.tick(sync_due)
    with links.store() as db:
        row = db.execute("SELECT retry, due FROM links").fetchone()
        assert row["retry"] and row["due"] > time.time() + 110
    sync.tick(sync_due)
    assert links.status("author")["sent"] == 0


@pytest.mark.parametrize("code", list(links.CONFLICTS))
def test_conflict_is_actionable_and_token_revoked(enabled, code):
    client, fake = enabled
    fake.conflict = code
    result = finish(client)
    assert result.status_code == 409 and result.json()["detail"] == links.CONFLICTS[code]
    assert links.status("author") == {"phase": "local"}
    assert fake.calls[-1] == ("oauth/revoke", {"token": "test-access"})


def test_score_times_rejudge_retry_deletion_and_relink(enabled, sharing):
    sharing[1]["author"].handle = "zoj_author"
    client, fake = enabled
    with connect() as db:
        insert(db, "new", language="java21")
        insert(db, "old", language="cpp17", status="wrong_answer")
        db.execute("UPDATE submissions SET created_at='2026-01-02T00:00:00+09:00' WHERE id='new'")
        db.execute("UPDATE submissions SET created_at='2026-01-01T00:00:00+09:00' WHERE id='old'")
    sync.sync_catalog()
    finish(client)
    fake.fail = True
    with pytest.raises(provider.Unavailable):
        sync.reconcile("author")
    fake.fail = False
    sync.reconcile("author")
    assert fake.writes[0] == fake.writes[1]
    original = fake.writes[0][0]
    assert original["language"] == {"family": "java", "name": "Java 21"}
    assert original["firstAcceptedAt"] == original["lastSubmittedAt"] == "2026-01-01T15:00:00.000Z"
    with connect() as db:
        db.execute("UPDATE submissions SET status='accepted' WHERE id='old'")
    sync.reconcile("author")
    item = fake.writes[-1][0]
    assert item["score"] == original["score"]
    assert item["firstAcceptedAt"] == "2025-12-31T15:00:00.000Z"
    assert item["language"] == {"family": "cpp", "name": "C++17"}
    assert item["lastSubmittedAt"] == original["lastSubmittedAt"]
    client.delete("/api/solved-ac", headers=headers("author"))
    sync.reconcile("author")
    assert finish(client).json()["phase"] == "active"
    assert fake.keys == {item["accountId"]} == {"zoj_author"} and "author" not in fake.keys
    with connect() as db:
        db.execute("DELETE FROM submissions")
    sync.reconcile("author")
    assert fake.writes[-1][0]["score"] is None and links.status("author")["sent"] == 0


def test_refusal_does_not_ack_or_starve_other_items(enabled):
    client, fake = enabled
    another_problem(2)
    with connect() as db:
        insert(db, "one")
        insert(db, "two", 2)
    finish(client)
    sync.sync_catalog()
    fake.refuse["1"] = "PROBLEM_NOT_FOUND"
    sync.reconcile("author")
    assert links.status("author")["sent"] == 1 and links.status("author")["refused"] == 1
    with links.store() as db:
        db.execute("UPDATE refusals SET retry_at=0")
    fake.refuse.clear()
    sync.sync_catalog()
    sync.reconcile("author")
    assert fake.batches[-1] == [(1, 100)]
    assert links.status("author")["refused"] == 0


@pytest.mark.parametrize("values,expected", [
    ({"class": 4, "solvedCount": 2077, "currentStreak": 8, "maxStreak": 73},
     {"class_level": 4, "solved_count": 2077, "streak": {"current": 8, "longest": 73}}),
    ({"class": 0, "solvedCount": 0, "currentStreak": 0, "maxStreak": 0},
     {"class_level": 0, "solved_count": 0, "streak": {"current": 0, "longest": 0}}),
    ({}, {"class_level": None, "solved_count": None, "streak": None}),
])
def test_private_practice_returns_cached_solved_stats(enabled, monkeypatch, values, expected):
    from test_inbox import call

    client, fake = enabled
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr("p" * 40))
    fake.profile_stats = values
    assert finish(client).status_code == 200
    calls = len(fake.calls)
    public = links.public_profile("author")["solved_ac"]
    assert not public.keys() & expected.keys()
    for action in ("stats", "records"):
        result = call(client, action=action).json()
        assert result["solved_ac"] == public | expected
    assert len(fake.calls) == calls


def test_private_practice_summary_tracks_link_and_hides_stale_details(enabled, monkeypatch):
    from test_inbox import call

    client, _ = enabled
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr("p" * 40))

    def stats(user="author"):
        return call(client, user=user, action="stats").json()

    def records(user="author", offset=0):
        return call(client, user=user, action="records", offset=offset).json()

    assert stats()["solved_phase"] == "local"
    local = records()
    assert "solved_ac" not in local
    assert finish(client).status_code == 200
    active = stats()
    assert active["solved_phase"] == "active"
    assert active["solved_ac"]["handle"] == "linked_user"
    assert active["solved_ac"]["tier"] == "골드 III"
    assert active["solved_ac_rank"] == 1 and active["zoj_rank"] is None
    assert records() == {**local, "solved_ac": active["solved_ac"], "solved_ac_rank": 1}
    assert "solved_ac" not in records("reader")
    assert "solved_ac" not in records(offset=24)
    assert "solved_phase" not in links.public_profile("author")
    assert stats("reader")["solved_phase"] == "local"
    assert "solved_ac" not in stats("reader")
    with links.store() as db:
        db.execute("UPDATE links SET checked=0")
    assert stats()["solved_phase"] == "checking"
    assert records() == local
    assert "solved_ac" not in stats()
    client.delete("/api/solved-ac", headers=headers("author"))
    assert stats()["solved_phase"] == "removing"
    assert records() == local
    assert "solved_ac" not in stats()
    monkeypatch.setattr(settings, "solved_enabled", False)
    assert "solved_phase" not in stats()


def test_local_problem_numbers_and_solved_ac_destinations(enabled):
    client, fake = enabled
    another_problem(4888)
    assert finish(client).status_code == 200
    assert links.contribution_destination("author", 1)["problem_id"] is None
    assert "solved_ac_problem_id" not in client.get("/api/problems/1").json()
    sync.sync_catalog()
    for number, remote in ((1, 320001), (4888, 324888)):
        problem = fake.problems[str(number)]
        assert (problem["problemId"], problem["number"]) == (str(number), number)
        assert links.contribution_destination("author", number)["problem_id"] == remote
        public = client.get(f"/api/problems/{number}").json()
        assert public["solved_ac_problem_id"] == remote
        assert "solved_contribution" not in public

    # The partner can change its assignment or withdraw it through the feed.
    changed = [{"problemId": 330012, "level": 4, "tags": []}]
    for seq, (assigned, expected) in enumerate([(changed, 330012), ([], None)], start=1):
        fake.feed.append({"type": "problem", "seq": seq, "problem": {
            "problemId": "4888", "removed": False, "solvedacProblems": assigned}})
        with links.store() as db:
            db.execute("UPDATE feed SET target=?", (seq,))
        sync.catalog.read_feed()
        assert links.contribution_destination("author", 4888)["problem_id"] == expected
        assert client.get("/api/problems/4888").json().get("solved_ac_problem_id") == expected


def test_contributions_only_on_partner_never_replay_legacy_votes(enabled):
    from problems_service import difficulty
    client, fake = enabled
    difficulty.init_difficulty()
    with connect() as db:
        insert(db, "one")
        insert(db, "two", account="reader")
    with difficulty.store(write=True) as db:
        for user in ("author", "reader"):
            db.execute("INSERT INTO tier_votes VALUES(1,?,1,1,'rated',9,NULL,'2026-01-01T11:12:13Z')", (user,))
    sync.sync_catalog()
    finish(client)
    sync.reconcile("author")
    sync.reconcile("author")
    sync.reconcile("author")
    assert not fake.votes
    with pytest.raises(provider.Unavailable):
        provider.write("contributions", [{"problemId": "1"}])
    assert fake.writes[0][0]["problemId"] == "1"
    def detail(owner):
        return client.get("/api/problems/1", headers=headers(owner)).json()
    assert detail("author")["solved_contribution"]["problem_id"] == 320001
    assert "difficulty_vote" not in detail("author")
    assert "difficulty_vote" not in detail("reader")
    assert detail("reader")["solved_contribution"] == {"linked": False, "problem_id": None}
    assert "solved_contribution" not in client.get("/api/problems/1").json()
    assert client.put("/api/problems/1/difficulty-vote", headers=headers("author"),
        json={"action": "withdraw", "revision": 1, "version": 1, "baseline": None}).status_code == 410
    client.delete("/api/solved-ac", headers=headers("author"))
    assert not detail("author")["solved_contribution"]["linked"]


def test_signed_webhook_only_schedules_work_and_feed_commit_is_atomic(enabled, monkeypatch):
    import hmac
    import json
    client, fake = enabled
    monkeypatch.setattr(settings, "solved_webhook_secret", SecretStr("test-webhook"))
    def webhook(kind="changes", delta=0, tamper=False):
        body = json.dumps({"type": kind, "ojId": "zoj", "cursor": 2, "sentAt": "2026-01-01T09:00:00.000Z"}).encode()
        stamp = str(int(time.time()) + delta)
        sig = hmac.new(b"test-webhook", stamp.encode()+b"."+body, hashlib.sha256).hexdigest()
        return client.post("/api/solved-ac/webhook", content=body + (b" " if tamper else b""),
                           headers={"Solvedac-Signature": f"t={stamp},v1={sig}"})
    assert webhook(tamper=True).status_code == webhook(delta=-310).status_code == 401
    assert webhook("test").status_code == 204
    with links.store() as db:
        assert db.execute("SELECT target FROM feed").fetchone()[0] == 0
    assert webhook().status_code == webhook().status_code == 204
    assert not fake.calls
    fake.feed = [{"type": "problem", "seq": 1, "problem": {"problemId": "1", "removed": False,
                  "solvedacProblems": [{"problemId": 200001, "level": 12, "tags": ["dp"]}]}},
                 {"type": "problem", "seq": 2, "problem": {}}]
    with pytest.raises(provider.Unavailable):
        sync.catalog.read_feed()
    with links.store() as db:
        assert tuple(db.execute("SELECT target,cursor FROM feed").fetchone()) == (2, 0)
        assert not db.execute("SELECT * FROM mapped_problems").fetchone()
    finish(client)
    fake.feed[1] = {"type": "account", "seq": 2, "account":
                    {"accountId": next(iter(fake.keys)), "linkedUser": None}}
    fake.keys.clear()
    sync.catalog.read_feed()
    assert links.contribution_destination("author", 1) == {"problem_id": 200001, "linked": True}
    sync.reconcile("author")
    assert links.status("author") == {"phase": "local"}
    with links.store() as db:
        assert db.execute("SELECT cursor FROM feed").fetchone()[0] == 2


def test_page_cursor_and_item_order_are_checked_before_ack(enabled, monkeypatch):
    client, fake = enabled
    sent = []
    def page(path, params):
        sent.append(params)
        return {"problems": [{"problemId": str(len(sent))}], "next": "two" if len(sent) == 1 else None}
    monkeypatch.setattr(provider, "judge", page)
    assert list(provider.pages("problems", "problems")) == [{"problemId": "1"}, {"problemId": "2"}]
    assert sent == [{"limit": 100}, {"limit": 100, "after": "two"}]
    another_problem(2)
    monkeypatch.setattr(provider, "judge", lambda path, **kw: {"results": [
        {"problemId": "2", "status": "created"}, {"problemId": "1", "status": "created"}]})
    with pytest.raises(provider.Unavailable):
        sync.sync_catalog()
    with links.store() as db:
        assert db.execute("SELECT COUNT(*) FROM catalog").fetchone()[0] == 0


def test_catalog_repair_only_resends_differences(enabled):
    client, fake = enabled
    another_problem(2)
    sync.sync_catalog()
    fake.problems["2"]["titles"][0]["title"] = "Unexpected"
    sync.catalog.audit_catalog()
    sync.sync_catalog()
    assert len(fake.catalogs) == 2
    assert [p["problemId"] for p in fake.catalogs[-1][0]] == ["2"]
    assert fake.problems["2"]["titles"][0]["title"] == "Original"
    sync.sync_catalog()
    assert len(fake.catalogs) == 2


def test_remote_recheck_failure_never_drops_acknowledged_link(enabled, monkeypatch):
    client, fake = enabled
    verified = provider.verified
    def throttle(*args):
        raise provider.Unavailable(70, rate_limited=True)
    monkeypatch.setattr(provider, "verified", throttle)
    assert finish(client).json()["phase"] == "checking"
    assert fake.keys and fake.calls[-1][0] == "oauth/revoke"
    assert not links.public_profile("author")
    monkeypatch.setattr(provider, "verified", verified)
    sync.reconcile("author")
    assert links.status("author")["phase"] == "active"


def test_sso_login_requires_signed_request_active_link_and_remote_identity(enabled, monkeypatch):
    import hmac
    import json
    import secrets

    client, fake = enabled
    key = "local-test-key-" * 4
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr(key))
    route = "/api/solved-ac/sso"

    def request(action, data, owner=None):
        body = json.dumps(dict(action=action, owner=owner, data=data, nonce=secrets.token_hex(8))).encode()
        stamp = str(int(time.time()))
        signature = hmac.new(key.encode(), b"zoj-solved-v1\n" + stamp.encode() + b"\n" + body, hashlib.sha256)
        return dict(content=body, headers={"X-ZOJ-Time": stamp, "X-ZOJ-Solved": signature.hexdigest()})

    proof = {"code": "test", "state": "s" * 43, "verifier": "v" * 86}
    grant = request("login-start", proof)
    assert client.post(route, content=grant["content"]).status_code == 401
    assert client.post(route, content=grant["content"]+b" ", headers=grant["headers"]).status_code == 401
    url = client.post(route, **grant).json()["url"]
    assert parse_qs(urlsplit(url).query)["scope"] == ["profile"]
    assert client.post(route, **grant).status_code == 409
    assert client.post(route, **request("login", proof)).json()["owner"] is None
    wrong = dict(begin(client), expected_id=53)
    assert client.post(route, **request("complete", wrong, "author")).status_code == 409
    assert not fake.keys
    correct = dict(begin(client), expected_id=52, zoj_handle="zoj_author")
    assert client.post(route, **request("complete", correct, "author")).json()["phase"] == "active"
    assert fake.keys == {"zoj_author"}
    fake.handle = "new_handle"
    assert client.post(route, **request("login", proof)).json()["owner"] == "author"
    fake.remote_id = 99
    assert client.post(route, **request("login", proof)).status_code == 409
    assert client.post(route, **request("recheck", {"id": 52})).status_code == 409


@pytest.mark.parametrize("value", ["0", "-2", "1,,2", "1,1", "01", "1,all", "ALL", "２",
                                   "1,2,3,4,5,6,7,8,9,10,11"])
def test_invalid_export_scope_fails_at_startup(monkeypatch, value):
    from problems_service.config import Config
    monkeypatch.setenv("PROBLEMS_SOLVED_PROBLEM_IDS", value)
    with pytest.raises(ValueError, match="solved_problem_ids"):
        Config()


def test_account_only_and_pilot_scope(enabled, monkeypatch):
    from problems_service import difficulty
    from problems_service.config import Config
    client, fake = enabled
    difficulty.init_difficulty()
    for n in range(2, 6):
        another_problem(n)
    with connect() as db:
        for n in range(1, 6):
            insert(db, str(n), n)
    with difficulty.store(write=True) as db:
        for n in range(1, 6):
            db.execute("INSERT INTO tier_votes VALUES(?,'author',1,1,'rated',9,NULL,'2026-01-01T11:12:13Z')", (n,))
    monkeypatch.delenv("PROBLEMS_SOLVED_PROBLEM_IDS", raising=False)
    assert Config().solved_problem_ids == Config(solved_problem_ids="").solved_problem_ids == frozenset()
    monkeypatch.setattr(settings, "solved_problem_ids", Config().solved_problem_ids)
    assert finish(client).status_code == 200
    sync.tick(0)
    assert links.status("author")["sync_scope"] == "off"
    assert not fake.catalogs and not fake.writes and not fake.votes
    assert links.contribution_destination("author", 1) is None
    monkeypatch.setenv("PROBLEMS_SOLVED_PROBLEM_IDS", "1, 2,3")
    monkeypatch.setattr(settings, "solved_problem_ids", Config().solved_problem_ids)
    assert not sync.sync_catalog()
    assert links.status("author")["sync_scope"] == "pilot"
    assert list(fake.problems) == ["1", "2", "3"]
    sync.reconcile("author")
    assert fake.batches == [[(1, 100), (2, 100), (3, 100)]]
    assert [links.contribution_destination("author", n)["problem_id"] for n in range(1, 4)] == [
        320001, 320002, 320003]
    monkeypatch.setattr(settings, "solved_problem_ids", frozenset({"2"}))
    sync.reconcile("author")
    assert not fake.votes
    with connect() as db:
        db.execute("UPDATE publications SET status='rejected' WHERE id IN (1,2)")
    sync.sync_catalog()
    assert fake.catalogs[-1] == ([], ["2"])
    assert set(fake.problems) == {"1", "3"}
    assert Config(solved_problem_ids="all").solved_problem_ids == "all"


def test_scope_change_during_retry_and_audit(enabled, monkeypatch):
    client, fake = enabled
    another_problem(2)
    with connect() as db:
        insert(db, "one")
        insert(db, "two", 2)
    finish(client)
    sync.sync_catalog()
    fake.fail = True
    with pytest.raises(provider.Unavailable):
        sync.reconcile("author")
    fake.fail = False
    monkeypatch.setattr(settings, "solved_problem_ids", frozenset({"2"}))
    fake.problems.pop("1")
    sync.catalog.audit_catalog()
    sync.sync_catalog()
    sync.reconcile("author")
    assert fake.batches == [[(2, 100)]]
    assert len(fake.catalogs) == 1
    with links.store() as db:
        assert db.execute("SELECT number FROM pending").fetchall()[0][0] == 1
        assert db.execute("SELECT sent FROM catalog WHERE number=1").fetchone()[0] > 0


@pytest.mark.parametrize("resource", ["problems", "problems/remove", "standings", "contributions"])
def test_reject_entire_mixed_batch_before_network(enabled, monkeypatch, resource):
    _, fake = enabled
    monkeypatch.setattr(settings, "solved_problem_ids", frozenset({"1"}))
    with pytest.raises(provider.Unavailable) as exc:
        provider.write(resource, [{"problemId": "1"}, {"problemId": "4"}])
    assert exc.value.code == "PROBLEM_OUT_OF_SCOPE"
    assert not fake.calls


def test_admin_link_status_contributions_retry_and_actor_scope(enabled, monkeypatch):
    from problems_service import difficulty
    from problems_service.db import now
    from test_core_admin import ADMIN, PREFIX, TOKEN

    client, _ = enabled
    owner = "66872f1c-a5de-42e6-87c0-c7af8cae5a37"
    with links.store() as db:
        db.execute("INSERT INTO links(owner,account_key,phase,consent,linked) VALUES(?,?,'active',?,?)",
                   (owner, "private-key", links.CONSENT, int(time.time())))
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(TOKEN))
    difficulty.init_difficulty()
    with connect() as db:
        insert(db, "a" * 32, account=owner, source="private-solution")
    with difficulty.store(write=True) as db:
        db.execute("INSERT INTO tier_votes VALUES(1,?,1,1,'rated',13,NULL,?)", (owner, now()))
    with links.store() as db:
        db.execute("INSERT INTO refusals VALUES('contributions',?,1,'REFUSED',?)", (owner, int(time.time())+3600))
    payload = {"account_id": owner}
    report = client.post(PREFIX + "/account-history", headers=ADMIN, json={"accounts": [payload]})
    row = report.json()["data"][owner]
    assert row["solved"]["phase"] == "active" and row["rated"] == row["submissions"] == 1
    assert not {"account_key", "remote_id", "proof"}.intersection(row["solved"])
    log = client.post(PREFIX + "/activity", headers=ADMIN, json={"account": payload, "kind": "execution"})
    assert log.json()["data"]["items"][0]["action"] == "submitted" and "private-solution" not in log.text
    url = PREFIX + "/accounts/" + owner
    headers = {**ADMIN, "X-Core-Admin-Session": "fixture"}
    scopes = ["users.view", "problems.content.view"]
    monkeypatch.setattr(sso, "call", lambda *a: {"account_id": ADMIN["X-Core-Admin-Actor"],
                                                "can_access_admin": True, "permissions": scopes})
    assert client.post(url + "/resync", headers=headers).status_code == 403
    votes = client.get(url + "/contributions", headers=headers).json()["data"]["items"]
    assert votes[0]["grade"] == "골드 III" and votes[0]["transfer"] == "excluded"
    scopes.extend(["users.update", "problems.content.update"])
    assert client.post(url + "/resync", headers=headers).status_code == 200
    assert client.post(url + "/resync", headers=headers).status_code == 429
    log = client.post(PREFIX + "/activity", headers=ADMIN, json={"kind": "operation"}).json()["data"]["items"]
    assert any(item["action"] == "sync_requested" and item["actor"] == ADMIN["X-Core-Admin-Actor"] for item in log)
    timeline = client.post(PREFIX + "/activity", headers=ADMIN, json={}).json()["data"]["items"]
    assert {"submitted", "sync_requested"} <= {item["action"] for item in timeline}
    for index, expected in enumerate(timeline[:2]):
        page = client.post(PREFIX + "/activity", headers=ADMIN, json={"limit": 1, "offset": index})
        assert page.json()["data"]["items"] == [expected]
    scoped = client.post(PREFIX + "/activity", headers=ADMIN, json={"account": payload})
    assert all(item["actor"] == owner for item in scoped.json()["data"]["items"])
    with links.store() as db:
        assert db.execute("SELECT refresh FROM links WHERE owner=?", (owner,)).fetchone()[0] == 1
        db.execute("UPDATE links SET consent=0")
    assert client.post(url + "/resync", headers=headers).status_code == 409



def test_public_partner_levels_tags_and_unchanged_local_fallback(enabled, monkeypatch):
    from problems_service import difficulty, catalog_algorithms, difficulty_admin
    from problems_service.profile_stats import profile_stats
    client, fake = enabled
    difficulty.init_difficulty()
    with difficulty.store(write=True) as db:
        db.execute("INSERT INTO tier_assignments VALUES(1,1,5,0,'seed','',NULL,'now')")
    with connect() as db:
        insert(db, "one")
        db.execute("""UPDATE publications SET document=json_set(document,'$.algorithm_ids',json('["strings"]'))""")
    def feed(level, tags):
        seq = len(fake.feed) + 1
        fake.feed.append({"type": "problem", "seq": seq, "problem": {
            "problemId": "1", "removed": False, "solvedacProblems": [
                {"problemId": 320001, "level": level, "tags": tags}]}})
        with links.store() as db:
            db.execute("UPDATE feed SET target=?", (seq,))
        sync.catalog.read_feed()
    def check_tier(level, provisional):
        with connect() as db:
            report = difficulty_admin.detail(db, 1, 20, 0)["problem"]
            assert report["level"] == level and report["provisional"] is provisional
            history = profile_stats(db, "author", 20, 0, 0, by_tier=True)["problems"][0]
        for item in [history, client.get("/api/problems").json()["items"][0], client.get("/api/problems/1").json(),
                     client.get("/api/public/submissions", headers=headers("author")).json()["items"][0]]:
            assert item["difficulty"] == difficulty.grade(level)
            assert bool(item.get("difficulty_provisional")) is provisional

    check_tier(5, True)
    feed(13, ["dp", "Dynamic-Programming", "new_partner_key", "NEW.partner-key"])
    check_tier(13, False)
    page = client.get("/api/problems?min_level=13&max_level=13&algorithm=dp").json()
    assert page["total"] == 1 and page["items"][0]["difficulty"] == "골드 III"
    assert client.get("/api/problems?algorithm=strings").json()["total"] == 1
    assert client.get("/api/problems?algorithm=strings,dp").json()["total"] == 1
    assert client.get("/api/problems?algorithm=dp,math").json()["total"] == 0
    assert client.get("/api/problems/random?topic=dp&algorithm=strings").json()["id"] == "1"
    assert client.get("/api/problems/random?max_level=5").status_code == 404
    detail = client.get("/api/problems/1").json()
    assert detail["difficulty"] == "골드 III" and not detail.get("difficulty_provisional")
    assert detail["algorithms"] == catalog_algorithms.display(["strings", "dp"])
    assert detail["solved_tags"] == ["new_partner_key"]
    with connect() as db:
        assert list(dict(catalog_algorithms.approved_tags(db))[1]) == ["strings", "dp"]
        assert profile_stats(db, "author", 20, 0, 0, by_tier=True)["problems"][0]["difficulty"] == "골드 III"
    feed(13, ["string", "z", "impl", "구현", "cartesian_tree"])
    assert client.get("/api/problems/1").json()["algorithms"] == [
        {"id": "strings", "label": "문자열"}, {"id": "z_function", "label": "Z 알고리즘"},
        {"id": "implementation", "label": "구현"}, {"id": "cartesian_tree", "label": "데카르트 트리"},
    ]
    assert client.get("/api/problems?algorithm=dp").json()["total"] == 0
    assert client.get("/api/problems?algorithm=cartesian_tree").json()["total"] == 1
    monkeypatch.setattr(settings, "solved_problem_ids", frozenset({"2"}))
    assert "solved_ac_problem_id" not in client.get("/api/problems/1").json()
    assert client.get("/api/problems?max_level=5&algorithm=strings").json()["total"] == 1
    monkeypatch.setattr(settings, "solved_problem_ids", "all")
    feed(0, [])
    check_tier(5, True)
    detail = client.get("/api/problems/1").json()
    assert detail["difficulty"] == "브론즈 I" and detail["difficulty_provisional"]
    assert detail["algorithms"] == catalog_algorithms.display(["strings"])


def test_new_approvals_and_translations_preserve_original_title(enabled):
    _, fake = enabled
    sync.sync_catalog()
    another_problem(2)
    with connect() as db:
        db.execute("""UPDATE publications SET title='사우나',document=json_set(document,
            '$.default_language','ko','$.translations.swedish.title','Saunas',
            '$.translations.icelandic.title','Sith') WHERE id=2""")
    sync.tick(0)
    assert [p["number"] for p in fake.catalogs[-1][0]] == [2]
    titles = fake.problems["2"]["titles"]
    assert [t for t in titles if t["isOriginal"]] == [{"language": "ko", "title": "사우나", "isOriginal": True}]
    assert {t["language"] for t in titles} == {"ko", "is", "sv"}


def test_first_full_solve_uses_the_submitted_revision_and_viewer(enabled):
    client, _ = enabled
    with connect() as db:
        db.execute("""UPDATE publications SET judge_spec=json_set(judge_spec,
                   '$.subtasks',json('[{"points":100}]')) WHERE id=1""")
        insert(db, "a", status="wrong_answer")
        insert(db, "b", status="wrong_answer")
        insert(db, "c", status="accepted")
        insert(db, "d", account="reader", status="accepted")
        db.execute("UPDATE submissions SET created_at='2026-01-02T12:00:00Z'")
        db.execute("UPDATE submissions SET score=99 WHERE id='a'")
        db.execute("UPDATE submissions SET score=100 WHERE id='b'")
        db.execute("""UPDATE publications SET judge_spec=json_set(judge_spec,
                   '$.subtasks',json('[{"points":200}]')) WHERE id=1""")
    for user, first in [("author", "b"), ("reader", "d")]:
        data = client.get("/api/problems/1", headers=headers(user)).json()
        assert data["first_solved_submission_id"] == first
    assert "first_solved_submission_id" not in client.get("/api/problems/1").json()
    assert "first_solved_submission_id" not in client.get("/api/problems", headers=headers("reader")).json()["items"][0]


def test_contribution_scan_is_private_paginated_and_detached_from_problem_reads(enabled, monkeypatch):
    from problems_service import solved_contributions as checks
    client, fake = enabled
    with connect() as db:
        insert(db, "one")
        insert(db, "two", account="reader")
    sync.sync_catalog()
    assert finish(client).status_code == 200
    def destination(user="author"):
        return client.get("/api/problems/1", headers=headers(user)).json()["solved_contribution"]
    pages = []
    def read(path, *, params):
        assert path == f"users/{fake.handle}/contributions"
        pages.append(params["page"])
        numbers = range(1, 21) if params["page"] == 1 else [320001]
        return {"page": params["page"], "pageSize": 20, "total": 21,
                "items": [{"problem": {"problemId": n}} for n in numbers]}
    with monkeypatch.context() as m:
        m.setattr(provider, "request", read)
        assert destination()["checking"] and not pages
        checks.refresh()
        assert pages == [1] and destination()["checking"]
        checks.refresh()
        assert pages == [1, 2] and destination()["contributed"]
        assert "contributed" not in destination("reader")
        with links.store() as db:
            assert db.execute("SELECT confirmed FROM contribution_checks").fetchone()[0] == "[320001]"
            db.execute("UPDATE contribution_checks SET due=0")
        m.setattr(provider, "request", lambda *a, **k: {"items": None})
        assert destination()["contributed"]
        checks.refresh()
        assert destination()["contributed"]
        with links.store() as db:
            db.execute("UPDATE contribution_checks SET due=0")
        m.setattr(provider, "request", lambda *a, **k: {"page": 1, "pageSize": 20, "total": 0, "items": []})
        checks.refresh()
        assert not destination().get("contributed")
    assert client.delete("/api/solved-ac", headers=headers("author")).is_success
    with links.store() as db:
        assert not db.execute("SELECT * FROM contribution_checks").fetchall()


def test_settings_checks_remote_unlink_without_waiting_or_losing_solutions(enabled, sharing, monkeypatch):
    client, fake = enabled
    sharing[1]["author"].handle = "valid.name"
    with connect() as db:
        insert(db, "original")
    proof = dict(begin(client), zoj_handle="forged")
    assert finish(client, data=proof).json()["phase"] == "active"
    assert fake.keys == {"valid.name"}
    sync.sync_catalog()
    sync.reconcile("author")
    assert links.status("author")["sent"] == 1
    with monkeypatch.context() as temp:
        def unavailable(*args):
            raise provider.Unavailable()
        temp.setattr(provider, "verified", unavailable)
        assert client.get("/api/solved-ac", headers=headers("author")).status_code == 503
        assert links.status("author")["phase"] == "active"
    fake.keys.clear()
    assert links.sso_operation("status", "author", {}) == {"phase": "local"}
    assert not links.public_ratings(["author"])
    with connect() as db:
        assert db.execute("SELECT count(*) FROM submissions WHERE id='original'").fetchone()[0] == 1


def test_legacy_name_is_synced_once_and_key_changes_only_on_fresh_consent(enabled, sharing, monkeypatch):
    client, fake = enabled
    old = "a" * 32
    with links.store() as db:
        db.execute("INSERT INTO identities VALUES('author',?)", (old,))
    fake.keys.add(old)
    sharing[1]["author"].handle = "local_name"
    monkeypatch.setattr(sso, "public_profiles", lambda ids: {"author": {"handle": "local_name"}})
    assert finish(client).json()["phase"] == "active"
    sync.reconcile("author")
    with links.store() as db:
        db.execute("UPDATE links SET refresh=1")
    sync.reconcile("author")
    assert fake.names == [{"accountId": old, "displayName": "local_name"}]
    assert fake.keys == {old}
    fake.keys.clear()
    assert client.get("/api/solved-ac", headers=headers("author")).json() == {"phase": "local"}
    assert finish(client).json()["phase"] == "active"
    assert fake.keys == {"local_name"}


def test_reused_handle_cannot_claim_a_previous_owners_history(enabled, sharing):
    client, fake = enabled
    sharing[1]["author"].handle = "reused"
    with links.store() as db:
        db.execute("INSERT INTO identities VALUES('other','reused')")
    assert finish(client).json()["phase"] == "active"
    assert len(fake.keys) == 1 and next(iter(fake.keys)).startswith("reused-")
    with links.store() as db:
        assert db.execute("SELECT account_key FROM identities WHERE owner='other'").fetchone()[0] == "reused"


def test_contest_qualifications_use_only_visible_cached_stats(enabled):
    client, fake = enabled
    fake.profile_stats = {"solvedCount": 2077}
    finish(client)
    calls = len(fake.calls)
    def snapshot():
        return links.sso_operation("contest-qualifications", None, {"accounts": ["author", "unknown"]})
    profiles = snapshot()
    assert list(profiles) == ["author"] and profiles["author"]["solved_count"] == 2077
    assert set(profiles["author"]) == {"solved_count", "handle", "checked", "affiliations"}
    assert len(fake.calls) == calls
    with links.store() as db:
        db.execute("UPDATE links SET checked=0")
    assert snapshot() == {}


def test_sso_image_offer_is_once_even_after_relink(enabled):
    client, fake = enabled
    def complete():
        return links.sso_operation("complete", "author", {**begin(client), "zoj_handle": "author"})

    assert complete()["offer_images"] is True
    assert "offer_images" not in links.sso_operation("status", "author", {})
    links.withdraw("author")
    links.forget("author")
    fake.keys.clear()
    assert "offer_images" not in complete()


def test_image_offer_survives_checking_and_is_private_to_sso(enabled):
    client, fake = enabled
    fake.profile_stats = {"profileImageUrl": "private-photo", "background": {
        "backgroundImageUrl": "banner", "fallbackBackgroundImageUrl": "fallback",
        "backgroundVideoUrl": "video"}}
    result = finish(client)
    assert result.json()["phase"] == "active"
    assert "private-photo" not in result.text and "offer_images" not in result.json()
    assert "offer_images" not in links.sso_link_status("author", {"phase": "checking"})
    assert links.sso_operation("status", "author", {})["offer_images"] is True
    assert "offer_images" not in links.sso_operation("status", "author", {})
    assert links.sso_operation("profile-image", "author", {"kind": "avatar"}) == {"urls": ["private-photo"]}
    assert links.sso_operation("profile-image", "author", {"kind": "banner"}) == {"urls": ["banner", "fallback"]}
    fake.profile_stats = {"profileImageUrl": 42, "background": False}
    for kind in ("avatar", "banner"):
        assert links.sso_operation("profile-image", "author", {"kind": kind}) == {"urls": []}


def test_images_require_current_verified_owner_and_consent(enabled):
    from fastapi import HTTPException

    client, fake = enabled
    assert finish(client).json()["phase"] == "active"

    def denied(owner):
        with pytest.raises(HTTPException) as exc:
            links.sso_operation("profile-image", owner, {"kind": "avatar"})
        assert exc.value.status_code == 409

    denied("other")
    fake.remote_id += 1
    denied("author")
    fake.remote_id -= 1
    with links.store() as db:
        db.execute("UPDATE links SET consent=0")
    denied("author")
    links.withdraw("author")
    denied("author")
