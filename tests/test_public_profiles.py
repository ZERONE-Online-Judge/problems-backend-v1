"""Public data projection and shortest accepted submissions."""

from problems_service import sso
from problems_service.db import connect
from test_practice_filters import insert
from test_revisions import problem
from test_submission_sharing import another_problem, create, finish, headers, sharing


def test_profile_counts_distinct_public_solves_and_ties(sharing, monkeypatch):
    browser, _ = sharing
    for number in (2, 3, 4):
        another_problem(number)
    with connect() as db:
        for owner, problems in (("author",[1,1,2,4]), ("reader",[2,3]), ("other",[1,2,3])):
            for i, pid in enumerate(problems):
                insert(db, f"{owner}-{i}", pid, owner)
        insert(db,"wa",3,"author",status="wrong_answer")
        db.execute("UPDATE publications SET status='pending' WHERE id=4")
        db.execute("UPDATE publications SET document=json_set(document,'$.difficulty','골드 III') WHERE id=2")
        db.execute("UPDATE submissions SET author_handle='previous' WHERE account_id='author'")

    def lookup(action, data):
        assert action == "accounts/by-handle"
        handle = data["handle"]
        return {"account_id":handle, "handle":handle, "email":"hidden",
                "avatar_url":"https://sso.zoj.kr/api/public/avatars/test/v.webp",
                "can_access_admin":True, "display_name":"hidden", "suspended":handle=="blocked"}

    monkeypatch.setattr(sso, "call", lookup)
    def profile(who="author", **params):
        return browser.get("/api/public/profiles/"+who,params=params)

    result = profile(limit=1)
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    data = result.json()
    assert set(data) == {"handle","avatar_url","avatar_emoji","solved_count","rank","service_admin","problems"}
    assert data["handle"]=="author" and data["avatar_url"].endswith("/v.webp") and data["service_admin"]
    assert data["solved_count"]==2 and data["rank"]==profile("reader").json()["rank"]==2
    assert profile("other").json()["rank"]==1
    assert set(data["problems"][0])=={"id","title","difficulty"}
    assert data["problems"][0]["difficulty"]=="골드 III"
    with connect() as db:
        db.execute("""UPDATE publications SET document=json_set(document,
                   '$.difficulty_provisional', json('true')) WHERE id=2""")
    assert profile(limit=1).json()["problems"][0] == {**data["problems"][0], "difficulty_provisional": True}
    assert [p["id"] for p in data["problems"]+profile(limit=1,offset=1).json()["problems"]]==["2","1"]
    assert profile("previous").json()["rank"] is None
    assert profile("previous").json()["problems"]==[]
    assert profile("blocked").status_code==404
    assert profile("someone@example.com").status_code==422
    assert profile(limit=101).status_code==422


def test_shortest_accepted_before_pagination_and_byte_tiebreak(sharing):
    browser, _ = sharing
    another_problem(2)
    for user, text, verdict, pid in [
        ("author","가","accepted",1), ("author","xx","accepted",1),
        ("reader","zz","accepted",1), ("reader","a","wrong_answer",1),
        ("reader","a",None,1), ("author","b","accepted",2),
    ]:
        row = create(browser, user, source=text, problem_id=pid)
        if verdict:
            finish(row["id"],verdict,100 if verdict=="accepted" else 0)
    def fetch(**params):
        return browser.get("/api/problems/1/submissions", headers=headers("other"),params=params)
    latest=fetch().json()
    assert latest["total"]==5 and latest["items"][0]["status"]=="waiting"
    results = fetch(sort="shortest",language_family="python").json()
    guest = browser.get("/api/problems/1/submissions?scope=all&sort=shortest&language_family=python&limit=1&offset=1")
    assert guest.status_code == 200 and guest.json()["total"] == 3
    assert [row["id"] for row in guest.json()["items"]] == [results["items"][1]["id"]]
    assert results["total"]==3
    assert [item["source_length_bytes"] for item in results["items"]]==[2,2,3]
    assert [item["author_handle"] for item in results["items"]]==["reader","author","author"]
    assert all(item["status"]=="accepted" and "source_code" not in item for item in results["items"])
    assert fetch(sort="shortest",limit=1,offset=1).json()["items"]==results["items"][1:2]
    assert fetch(sort="shortest",handle="author").json()["total"]==2
    assert fetch(sort="shortest",status="wrong_answer").status_code==422
    assert fetch(sort="bad").status_code==422
