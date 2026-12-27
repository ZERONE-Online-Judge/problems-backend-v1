from problems_service import sso, solved_ac, solved_provider
from problems_service.db import connect
from test_practice_filters import insert
from test_solved_ac import enabled, finish
from test_submission_sharing import another_problem, sharing
from test_revisions import problem


def test_rankings_do_not_duplicate_or_leak_and_keep_search_rank(sharing):
    client, _ = sharing
    another_problem(2)
    another_problem(3)
    with connect() as db:
        for idx, (owner, pid) in enumerate([("anna",1), ("anna",1), ("anna",2), ("brad",1), ("carl",1), ("drew",3)]):
            insert(db, str(idx), problem=pid, account=owner)
        db.execute("UPDATE publications SET status='pending' WHERE id=3")
        insert(db, "failed", account="lost", status="wrong_answer")
    value = client.get("/api/rankings?order=solved").json()
    assert [(p["rank"], p["solved"]) for p in value["items"]] == [(1,2),(2,1),(2,1)]
    assert value["total"] == 3 and "account_id" not in str(value)
    assert client.get("/api/rankings?order=zoj&offset=1&limit=1").json()["items"][0]["handle"] == "brad"
    assert client.get("/api/rankings?order=solved&q=@CARL").json()["items"][0]["rank"] == 2
    assert client.get("/api/rankings").json()["items"][0]["rank_sum"] == 2
    assert client.get("/api/rankings?order=solved_ac").json()["items"] == []
    assert client.get("/api/rankings?order=invalid").status_code == 422


def test_rankings_affiliations_and_unlink(enabled, monkeypatch):
    client, fake = enabled
    with connect() as db:
        insert(db, "a")
    assert finish(client).json()["phase"] == "active"
    profile = solved_provider.Profile(id=fake.remote_id, handle=fake.handle, rating=1234, tier=13, affiliations=[
        {"type":"university","affiliationId":12,"name":"정답대"},
        {"type":"university","affiliationId":12,"name":"정답대"},
        {"type":"company","affiliationId":99,"name":"ignore"}])
    solved_ac.save_profile("author",profile)
    assert client.get("/api/rankings?order=schools").json()["items"] == [
        {"rank":1, "members":1, "solved":1, "id":"12", "name":"정답대"}]
    person = client.get("/api/rankings?order=solved_ac&school=12").json()["items"][0]
    assert person["solved_ac_score"] == 1234 and person["zoj_score"] != 1234
    assert client.get("/api/rankings?order=zoj&school=99").json()["total"] == 0
    monkeypatch.setattr(sso, "enabled", lambda: True)
    monkeypatch.setattr(sso, "call", lambda *args: {"profiles": {}})
    assert client.get("/api/rankings").json()["total"] == 0
    monkeypatch.setattr(sso, "call", lambda *args: {"profiles": {"author":{"handle":"current"}}})
    assert client.get("/api/rankings").json()["items"][0]["handle"] == "current"
    with solved_ac.store() as db:
        db.execute("UPDATE links SET checked=0")
    assert client.get("/api/rankings?order=schools").json()["total"] == 0
    solved_ac.forget("author")
    assert client.get("/api/rankings?order=solved_ac").json()["total"] == 0
