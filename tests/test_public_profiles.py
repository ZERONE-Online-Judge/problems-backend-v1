"""Public data projection and shortest accepted submissions."""

import json
from datetime import date

from problems_service import revisions, sso
from problems_service.profile_stats import streaks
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
        assert action == "public-profiles/by-handle"
        handle = data["handle"]
        return {"account_id":handle, "handle":handle, "email":"hidden",
                "avatar_url":"https://sso.zoj.kr/api/public/avatars/test/v.webp",
                "service_admin":True, "display_name":"hidden", "suspended":handle=="blocked"}

    monkeypatch.setattr(sso, "call", lookup)
    def profile(who="author", **params):
        return browser.get("/api/public/profiles/"+who,params=params)

    result = profile(limit=1)
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    data = result.json()
    assert set(data) == {
        "handle", "avatar_url", "banner_url", "avatar_emoji", "solved_count", "rank", "zoj_rank", "solved_ac_rank", "service_admin", "problems",
        "unsolved_count", "unsolved_problems", "submission_count", "verdict_counts", "languages", "activity", "today", "streak", "rating",
    }
    assert data["submission_count"] == 4
    assert data["verdict_counts"] == {"accepted": 3, "wrong_answer": 1}
    assert data["unsolved_count"] == 1 and data["unsolved_problems"][0]["id"] == "3"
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
    assert profile(limit=1000, problems_only=True).status_code == 200
    assert profile(limit=1001).status_code == 422
    assert browser.get("/api/problems?limit=1000").status_code == 200
    assert browser.get("/api/problems?limit=1001").status_code == 422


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


def test_profile_verdicts_calendar_and_language_families(sharing, monkeypatch):
    browser, _ = sharing
    monkeypatch.setattr(sso, "call", lambda _, data: {"account_id": "author", "handle": data["handle"]})
    for number in (2, 3, 4, 5):
        another_problem(number)
    with connect() as db:
        for key, pid, language, status in [
            ("failed", 1, "python3", "wrong_answer"),
            ("solved", 1, "python311", "accepted"),
            ("again", 1, "pypy3", "accepted"),
            ("cpp", 1, "cpp17", "accepted"),
            ("part", 2, "cpp20", "time_limit_exceeded"),
            ("ce", 3, "cpp17", "compile_error"),
            ("err", 4, "python311", "system_error"),
            ("pending", 4, "python311", "judging"),
            ("hidden", 5, "java21", "accepted"),
        ]:
            insert(db, key, pid, "author", language=language, status=status, source="PRIVATE")
        db.execute("UPDATE submissions SET created_at='2025-12-31T14:59:59+00:00', message='PRIVATE'")
        db.execute("UPDATE submissions SET created_at='2025-12-31T15:00:00+00:00' WHERE id='solved'")
        db.execute("UPDATE submissions SET score=25 WHERE id='part'")
        db.execute("UPDATE publications SET status='pending' WHERE id=5")
    url = "/api/public/profiles/author"
    response = browser.get(url, params={"limit": 1})
    assert response.status_code == 200 and "PRIVATE" not in response.text
    data = response.json()
    assert data["submission_count"] == 6
    assert data["activity"] == [
        {"date": "2025-12-31", "submissions": 5, "solved": 1},
        {"date": "2026-01-01", "submissions": 1, "solved": 0},
    ]
    assert data["verdict_counts"] == {"accepted": 3, "wrong_answer": 1, "partial": 1, "compile_error": 1}
    assert data["solved_count"] == 1 and data["unsolved_count"] == 2
    assert data["languages"] == [
        {"family": "cpp", "submission_count": 3, "accepted_count": 1, "solved_count": 1},
        {"family": "python", "submission_count": 3, "accepted_count": 2, "solved_count": 1},
    ]
    page2 = browser.get(url, params={"limit": 1, "unsolved_offset": 1, "problems_only": True}).json()
    assert "rating" not in page2 and "activity" not in page2 and "rank" not in page2
    assert data["problems"] == page2["problems"]
    assert [p["id"] for p in data["unsolved_problems"] + page2["unsolved_problems"]] == ["3", "2"]
    assert browser.get(url, params={"unsolved_offset": -1}).status_code == 422


def test_profile_counts_full_score_for_the_pinned_revision(sharing, monkeypatch):
    browser, _ = sharing
    monkeypatch.setattr(sso, "call", lambda _, data: {"account_id": data["handle"], "handle": data["handle"]})
    with connect() as db:
        insert(db, "score", status="wrong_answer")
        db.execute("UPDATE submissions SET score=100 WHERE id='score'")
        before = revisions.ensure_current_revision(db, 1)
        spec = json.loads(before['judge_spec'])
        spec['subtasks'][0]['points'] = 200
        revisions._publish(db, dict(db.execute('SELECT * FROM publications WHERE id=1').fetchone()), before,
            title=before['title'], document=json.loads(before['document']), judge_spec=spec, digest=before['digest'],
            asset_digest=before['asset_digest'], actor='manager', reason='Scoring revision', source={})
    data = browser.get("/api/public/profiles/author").json()
    assert data["verdict_counts"] == {"accepted": 1}
    assert data["rank"] == 1 and data["solved_count"] == 1 and not data["unsolved_count"]
    assert data["languages"][0]["solved_count"] == 1
    empty = browser.get("/api/public/profiles/reader").json()
    assert not empty["submission_count"] and not empty["languages"] and not empty["activity"]


def test_first_solve_streaks_cross_calendar_boundaries_and_allow_today():
    days = ["2024-02-28", "2024-02-29", "2024-03-01", "2024-12-31", "2025-01-01"]
    assert streaks(days, date(2025, 1, 1)) == {"current": 2, "longest": 3}
    assert streaks(days, date(2025, 1, 2)) == {"current": 2, "longest": 3}
    assert streaks(days, date(2025, 1, 3)) == {"current": 0, "longest": 3}
    assert streaks([], date(2025, 1, 2)) == {"current": 0, "longest": 0}


def test_profile_rating_uses_current_tiers_and_only_first_public_full_solves(sharing, monkeypatch):
    from problems_service import difficulty

    browser, _ = sharing
    monkeypatch.setattr(sso, "call", lambda _, data: {"account_id": data["handle"], "handle": data["handle"]})
    another_problem(2)
    another_problem(3)
    with connect() as db:
        for i, pid in enumerate([1, 1, 2, 3]):
            insert(db, str(i), pid, status="wrong_answer" if pid == 2 else "accepted")
            db.execute("UPDATE submissions SET created_at=? WHERE id=?", (f"2026-01-0{i+1}T15:00:00Z", str(i)))
        db.execute("UPDATE submissions SET score=25 WHERE problem_id=2")
        db.execute("UPDATE publications SET status='pending' WHERE id=3")
        db.execute("UPDATE publications SET document=json_set(document,'$.difficulty','골드 III')")
    url = "/api/public/profiles/author"
    assert browser.get(url).json()["rating"]["base"] == 13
    difficulty.init_difficulty()
    with difficulty.store(write=True) as db:
        db.execute("INSERT INTO tier_assignments VALUES(1,1,30,1,'test','test',NULL,'2026-01-01')")
    data = browser.get(url).json()
    rating = data["rating"]
    assert rating["top_problems"] == data["problems"]
    assert rating["top_problems"][0]["difficulty_provisional"]
    assert rating["base"] == 30 and rating["bonus"] == 1
    assert rating["history"] == [{"date": "2026-01-02", "score": 31}]
    assert rating["tier"] == "브론즈 V" and rating["next_score"] == 60
    assert browser.get(url, params={"offset": 1}).json()["rating"] == rating


def test_rating_top_100_and_thresholds():
    from problems_service.user_rating import standing, user_rating

    assert standing(450) == {"score": 450, "tier": "실버 III", "next_tier": "실버 II",
                             "floor": 400, "next_score": 500}
    assert standing(3400)["tier"] == "마스터 I" and standing(3500)["next_score"] is None
    assert user_rating([])["score"] == 0 and user_rating([])["tier"] == "미배정"
    assert user_rating([("2026-01-01", None, 1)])["tier"] == "새싹"
    solves = [("2026-01-01", 1, i) for i in range(101, 0, -1)]
    solves += [("2026-01-02", 35, 102), ("2026-01-02", None, 103)]
    rating = user_rating(solves)
    assert rating["top_ids"] == [102, *range(1, 100)]
    assert rating["base"] == 134 and rating["bonus"] == 57
    assert rating["history"] == [{"date": "2026-01-01", "score": 156}, {"date": "2026-01-02", "score": 191}]


def test_list_tiers_match_profiles_and_ignore_duplicate_partial_and_private_solves(sharing, monkeypatch):
    from problems_service import difficulty, user_rating

    browser, _ = sharing
    monkeypatch.setattr(sso, "call", lambda _, data: {"account_id": data["handle"], "handle": data["handle"]})
    for pid in (2, 3, 4):
        another_problem(pid)
    with connect() as db:
        insert(db, "accepted", 1, "author")
        insert(db, "duplicate", 1, "author")
        insert(db, "full", 2, "author", status="wrong_answer")
        insert(db, "partial", 2, "reader", status="time_limit_exceeded")
        insert(db, "hidden", 3, "reader")
        insert(db, "other", 4, "other")
        db.execute("UPDATE submissions SET score=100 WHERE id='full'")
        db.execute("UPDATE submissions SET score=50 WHERE id='partial'")
        db.execute("UPDATE publications SET document=json_set(document, '$.difficulty', '골드 V')")
        db.execute("UPDATE publications SET status='pending' WHERE id=3")
    difficulty.init_difficulty()
    with difficulty.store(write=True) as db:
        db.execute("INSERT INTO tier_assignments VALUES(1,1,18,1,'test','test',NULL,'2026-01-01')")
    expected = {"author": "브론즈 V", "reader": "미배정", "other": "새싹"}
    assert {key: browser.get('/api/public/profiles/'+key).json()['rating']['tier'] for key in expected} == expected
    assert browser.get('/api/auth/general/problems-id', headers=headers('author')).json()['data']['user_tier'] == '브론즈 V'
    batches = []
    original = user_rating.difficulty.catalog_tiers
    def track(db):
        batches.append(db)
        return original(db)
    monkeypatch.setattr(user_rating.difficulty, 'catalog_tiers', track)
    for url in ('/api/public/submissions', '/api/problems/2/submissions', '/api/submissions'):
        batches.clear()
        response = browser.get(url, headers=headers('author'))
        assert response.status_code == 200 and len(batches) == 1
        items = response.json()['items']
        assert items and all(row['user_tier'] == expected[row['author_handle']] for row in items)
        assert all('account_id' not in row and 'rating' not in row for row in items)


def test_list_tiers_stop_at_the_same_100_problems_as_profile(sharing):
    from problems_service.user_rating import account_tiers, user_rating

    with connect() as db:
        db.execute("UPDATE publications SET document=json_set(document, '$.difficulty', '실버 IV')")
        for pid in range(2, 111):
            db.execute("""INSERT INTO publications (id,source_kind,source_id,source_revision,digest,author_id,
                author_name,title,document,judge_spec,status,requested_at)
                SELECT ?,source_kind,?,source_revision,digest,author_id,author_name,title,document,judge_spec,status,requested_at
                FROM publications WHERE id=1""", (pid, str(pid)))
        db.execute("""INSERT INTO submissions (id,problem_id,account_id,language,status,source_code,created_at,updated_at)
            SELECT id,id,'owner','cpp17','accepted','',requested_at,requested_at FROM publications""")
    expected = user_rating([("2026-01-01", 7, pid) for pid in range(1, 111)])
    assert expected["tier"] == "실버 I"
    assert account_tiers(["owner", "owner", None, "other"]) == {"owner": "실버 I", "other": "미배정"}
