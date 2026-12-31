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
    assert [(p["rank"], p["solved"]) for p in value["items"]] == [(1,2),(2,1),(2,1),(4,0)]
    assert value["items"][-1]["handle"] == "lost"
    assert value["total"] == 4 and "account_id" not in str(value)
    assert client.get("/api/rankings?order=zoj&offset=1&limit=1").json()["items"][0]["handle"] == "brad"
    assert client.get("/api/rankings?order=solved&q=@CARL").json()["items"][0]["rank"] == 2
    assert client.get("/api/rankings").json() == client.get("/api/rankings?order=zoj").json()
    assert client.get("/api/rankings?order=solved_ac").json()["items"] == []
    assert client.get("/api/rankings?order=invalid").status_code == 422


def test_rankings_default_to_fifty_rows_and_keep_ties_across_pages(sharing):
    client, _ = sharing
    handles = [f"player{i:02}" for i in range(51)]
    with connect() as db:
        for handle in handles:
            insert(db, handle, account=handle)
    first = client.get("/api/rankings").json()
    second = client.get("/api/rankings?offset=50").json()
    assert first["total"] == second["total"] == 51
    assert [row["handle"] for row in first["items"]] == handles[:50]
    assert [(row["handle"], row["rank"]) for row in second["items"]] == [(handles[50], 1)]


def test_exact_search_preserves_rank_among_similar_handles(sharing):
    client, _ = sharing
    with connect() as db:
        insert(db, "winner", account="anna123")
        insert(db, "other", account="anna", status="wrong_answer")
    path = "/api/rankings?order=solved&q=@ANNA&limit=1"
    assert client.get(path).json()["items"][0]["handle"] == "anna123"
    result = client.get(path + "&exact=true").json()
    assert result["total"] == 1 and result["ranked_count"] == 2
    assert result["items"][0]["handle"] == "anna" and result["items"][0]["rank"] == 2
    assert client.get("/api/rankings?q=ann&exact=true").json()["items"] == []


def test_my_rank_uses_the_same_standings_before_search_and_pagination(sharing):
    client, _ = sharing
    another_problem(2)
    with connect() as db:
        for owner, ids in (("author", [1, 2]), ("reader", [1]), ("other", [1])):
            for pid in ids:
                insert(db, owner + str(pid), account=owner, problem=pid)
    headers = {"Authorization": "Bearer reader"}
    path = "/api/rankings?order=solved"
    page = client.get(path + "&limit=1", headers=headers).json()
    assert page["mine"]["rank"] == 2 and page["mine"]["handle"] == "reader"
    assert page["total"] == 3 and [row["handle"] for row in page["items"]] == ["author"]
    assert client.get(path + "&q=author", headers=headers).json()["mine"] == page["mine"]
    assert client.get(path + "&q=reader", headers=headers).json()["items"] == [page["mine"]]
    assert "mine" not in client.get(path).json()
    for criteria in ("solved&school=999", "solved_ac", "schools"):
        assert "mine" not in client.get("/api/rankings?order=" + criteria, headers=headers).json()


def test_rankings_affiliations_and_unlink(enabled, monkeypatch):
    client, fake = enabled
    with connect() as db:
        insert(db, "a")
    assert finish(client).json()["phase"] == "active"
    profile = solved_provider.Profile(id=fake.remote_id, handle=fake.handle, rating=1234, tier=13, affiliations=[
        {"type":"university","affiliationId":12,"name":"정답대"},
        {"type":"university","affiliationId":12,"name":"정답대"},
        {"type":"university","affiliationId":13,"name":"알고리즘대"},
        {"type":"company","affiliationId":99,"name":" ZOJ "},
        {"type":"company","affiliationId":False,"name":"bad id"},
        {"type":"school","affiliationId":45,"name":"  "}])
    expected = [
        {"id": "99", "name": "ZOJ", "kind": "company"},
        {"id": "13", "name": "알고리즘대", "kind": "school"},
        {"id": "12", "name": "정답대", "kind": "school"},
    ]
    solved_ac.save_profile("author", profile)
    assert solved_ac.status("author")["affiliation_sync"]
    assert solved_ac.status("author")["affiliations"] == expected

    def unexpected_fetch(*_):
        raise AssertionError("Disabling affiliation sync should work offline")

    monkeypatch.setattr(solved_provider, "verified", unexpected_fetch)
    result = solved_ac.sso_operation("affiliation-sync", "author", {"enabled": False})
    assert not result["affiliation_sync"] and not result["affiliations"]
    solved_ac.save_profile("author", profile)
    with solved_ac.store() as db:
        assert tuple(db.execute("SELECT schools, affiliation_types FROM links WHERE owner='author'").fetchone()) == (None, None)
    assert not solved_ac.public_profile("author")["solved_ac"]["affiliations"]
    assert not client.get("/api/rankings?order=schools").json()["items"]
    assert client.get("/api/rankings?order=solved_ac").json()["items"][0]["solved_ac_score"] == 1234
    monkeypatch.setattr(solved_provider, "verified", lambda *_: profile)
    result = solved_ac.sso_operation("affiliation-sync", "author", {"enabled": True})
    assert result["affiliation_sync"] and result["affiliations"] == expected
    solved_ac.save_profile("author",profile)
    assert client.get("/api/rankings?order=schools").json()["items"] == [
        {**affiliation, "rank": 1, "members": 1, "solved": 1} for affiliation in expected]
    assert solved_ac.public_profile("author")["solved_ac"]["affiliations"] == expected
    assert solved_ac.account_profile("author")["solved_ac"]["affiliations"] == expected
    assert client.get("/api/rankings?order=zoj").json()["total"] == 1
    for affiliation in expected:
        assert client.get("/api/rankings?order=zoj&school=" + affiliation["id"]).json()["total"] == 1
    person = client.get("/api/rankings?order=solved_ac&school=12").json()["items"][0]
    assert person["solved_ac_score"] == 1234 and person["zoj_score"] != 1234
    assert person["affiliations"] == expected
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


def test_overall_uses_local_rating_then_solve_count_even_for_linked_accounts(sharing, monkeypatch):
    client, _ = sharing
    for pid in (2, 3, 4):
        another_problem(pid)
    with connect() as db:
        for pid, tier in enumerate(["골드 V", "브론즈 V", "브론즈 IV", "브론즈 III"], 1):
            db.execute("UPDATE publications SET document=json_set(document, '$.difficulty', ?) WHERE id=?", (tier, pid))
        for owner, ids in (("hard", [1]), ("more", [2, 3]), ("linked", [4]), ("other", [4])):
            for pid in ids:
                insert(db, owner + str(pid), account=owner, problem=pid)
    def rankings(order):
        return client.get("/api/rankings", params={"order": order}).json()["items"]

    def local():
        return [(r["handle"], r["zoj_score"], r["solved"], r["rank"]) for r in rankings("overall")]
    expected = [("hard", 12, 1, 1), ("more", 4, 2, 2), ("linked", 4, 1, 3), ("other", 4, 1, 3)]
    assert local() == expected
    monkeypatch.setattr(solved_ac, "ranking_profiles", lambda: {
        "linked": {"tier": "루비 I", "score": 2900}, "hard": {"tier": "브론즈 IV", "score": 65},
    })
    assert local() == expected
    assert rankings("zoj") == rankings("overall")
    assert [row["handle"] for row in rankings("solved_ac")] == ["linked", "hard"]
    assert rankings("solved")[0]["handle"] == "more"
    assert not ({"rank_sum", "solve_rank", "tier_rank"} & rankings("overall")[0].keys())


def test_monthly_uses_first_full_solve_in_kst_and_keeps_lifetime_rating(sharing, monkeypatch):
    from datetime import datetime
    from problems_service import rankings

    client, _ = sharing
    for pid in (2, 3, 4):
        another_problem(pid)
    with connect() as db:
        def add(name, pid, stamp, account="anna", status="accepted", score=0):
            insert(db, name, problem=pid, account=account, status=status)
            db.execute("UPDATE submissions SET created_at=?, score=? WHERE id=?", (stamp + "+00:00", score, name))

        add("old", 1, "2023-12-31T14:59:59.999999")
        add("repeat", 1, "2024-01-01T03:00:00")
        add("miss", 2, "2023-12-31T14:55:00", status="wrong_answer", score=50)
        add("first", 2, "2023-12-31T15:00:00")
        add("full", 3, "2024-01-31T14:59:59.999999", status="wrong_answer", score=100)
        add("other", 2, "2024-01-31T14:59:59", account="brad")
        add("other_repeat", 2, "2024-01-31T14:59:59.999999", account="brad")
        add("february", 1, "2024-01-31T15:00:00", account="carl")
        add("leap", 2, "2024-02-29T14:59:59", account="carl")
        add("march", 3, "2024-02-29T15:00:00", account="carl")
        add("hidden", 4, "2024-01-31T14:59:59", account="drew")
        db.execute("UPDATE publications SET status='pending' WHERE id=4")

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.fromisoformat("2024-02-29T15:01:00+00:00").astimezone(tz)
    monkeypatch.setattr(rankings, "datetime", Clock)
    path = "/api/rankings?order=monthly"
    march = client.get(path).json()
    assert march["month"] == march["current_month"] == "2024-03"
    assert march["items"][0]["monthly_solved"] == 1
    assert client.get(path + "&month=2024-02").json()["items"][0]["monthly_solved"] == 2
    jan = client.get(path + "&month=2024-01").json()
    assert jan["month"] == "2024-01" and jan["current_month"] == "2024-03"
    assert jan["has_previous_month"]
    assert not client.get(path + "&month=2023-12").json()["has_previous_month"]
    assert [(r["handle"], r["monthly_solved"], r["solved"], r["rank"]) for r in jan["items"]] == [
        ("anna", 2, 3, 1), ("brad", 1, 1, 2), ("carl", 0, 3, 3)]
    assert jan["items"][0]["zoj_score"] == client.get("/api/rankings?q=anna").json()["items"][0]["zoj_score"]
    assert client.get(path + "&month=2024-01&q=brad").json()["items"][0]["rank"] == 2
    assert [r["rank"] for r in client.get(path + "&month=2023-11").json()["items"]] == [1, 1, 1]
    for bad in ("2024-04", "2023-00", "2023-13", "2023-1", "foo"):
        assert client.get(path + "&month=" + bad).status_code == 422


def test_school_drilldown_uses_local_solve_counts_including_zero(sharing, monkeypatch):
    client, _ = sharing
    with connect() as db:
        insert(db, "one", account="active")
    monkeypatch.setattr(sso, "enabled", lambda: True)
    monkeypatch.setattr(sso, "call", lambda _, data: {
        "profiles": {owner: {"handle": owner} for owner in data["account_ids"]}})
    monkeypatch.setattr(solved_ac, "ranking_profiles", lambda: {
        "idle": {"score": 2900, "tier": "루비 I", "affiliations": [{"id":"23", "name":"학교", "kind":"school"}]},
        "active": {"score": 40, "tier": "브론즈 V", "affiliations": [{"id":"23", "name":"학교", "kind":"school"}]},
    })
    assert client.get("/api/rankings?order=schools").json()["items"][0]["members"] == 2
    people = client.get("/api/rankings?order=solved&school=23").json()["items"]
    assert [(p["handle"], p["solved"]) for p in people] == [("active", 1), ("idle", 0)]
    assert client.get("/api/rankings?order=overall&school=23").json()["total"] == 2


def test_daily_and_weekly_follow_kst_midnight_and_monday(sharing, monkeypatch):
    from datetime import datetime
    from problems_service import rankings

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.fromisoformat("2026-01-04T15:01:00+00:00").astimezone(tz)

    monkeypatch.setattr(rankings, "datetime", Clock)
    client, _ = sharing
    another_problem(2)
    with connect() as db:
        def add(name, owner, pid, stamp):
            insert(db, name, problem=pid, account=owner)
            db.execute("UPDATE submissions SET created_at=? WHERE id=?", (stamp + "+00:00", name))

        add("last", "anna", 1, "2025-12-28T14:59:59.999999")
        add("repeat", "anna", 1, "2025-12-28T15:00:00")
        add("monday", "brad", 1, "2025-12-28T15:00:00")
        add("sunday", "brad", 2, "2026-01-04T14:59:59.999999")
        add("tie", "anna", 2, "2026-01-04T14:55:00")
        add("repeatNext", "brad", 2, "2026-01-04T15:00:00")
        add("today", "carl", 2, "2026-01-04T15:00:00")

    for order, unit in (("daily", "day"), ("weekly", "week")):
        path = "/api/rankings?order=" + order
        now = client.get(path).json()
        assert now[unit] == now["current_" + unit] == "2026-01-05"
        assert now["has_previous_" + unit]
        assert [(r["handle"], r[order + "_solved"]) for r in now["items"]] == [("carl", 1), ("anna", 0), ("brad", 0)]
        assert not client.get(path + "&" + unit + "=2025-12-28").json()["has_previous_" + unit]
        for bad in ("2026-01-12", "2025-02-29", "2026-01-00", "2025-1-2", "foo"):
            assert client.get(path + "&" + unit + "=" + bad).status_code == 422

    daily = client.get("/api/rankings?order=daily&day=2026-01-04").json()
    assert [(r["handle"], r["daily_solved"], r["rank"]) for r in daily["items"]] == [
        ("anna", 1, 1), ("brad", 1, 1), ("carl", 0, 3)]
    assert client.get("/api/rankings?order=daily&day=2026-01-03").json()["total"] == 3
    week = "/api/rankings?order=weekly&week=2026-01-04"
    weekly = client.get(week).json()
    assert weekly["week"] == "2025-12-29"
    assert [(r["handle"], r["weekly_solved"], r["solved"], r["rank"]) for r in weekly["items"]] == [
        ("brad", 2, 2, 1), ("anna", 1, 2, 2), ("carl", 0, 1, 3)]
    assert client.get(week + "&q=anna").json()["items"][0]["rank"] == 2


def test_profile_ranks_match_visible_leaderboards_and_preserve_ties(enabled, monkeypatch):
    from problems_service.inbox import practice_records

    client, _ = enabled
    another_problem(2)
    another_problem(3)
    with connect() as db:
        for pid, level in enumerate(["골드 V", "브론즈 V", "브론즈 II"], 1):
            db.execute("UPDATE publications SET document=json_set(document, '$.difficulty', ?) WHERE id=?", (level, pid))
        for owner, ids in (("anna", [1]), ("brad", [2, 3]), ("carl", [1]), ("hidden", [1, 2, 3]), ("admin", [1, 2, 3])):
            for pid in ids:
                insert(db, owner + str(pid), account=owner, problem=pid)

    def public_info(owner):
        return {"handle": owner, **({"status_message": "매일 한 문제", "avatar_url": "https://sso.zoj.kr/avatar.webp",
                                     "avatar_emoji": "🍎"} if owner == "anna" else {})}

    def lookup(action, data):
        if action == "operator-badges":
            return {"badges": {}}
        if action == "public-profiles/by-handle":
            return {"account_id": data["handle"], **public_info(data["handle"])}
        if action == "ranking-profiles":
            if data["after"] == "carl":
                return {"profiles": {k: public_info(k) for k in ("idle", "never")}}
            assert data["after"] == ""
            return {"profiles": {k: public_info(k) for k in ("admin", "anna", "brad", "carl")}, "next": "carl"}
        assert action == "public-profiles"
        return {"profiles": {owner: public_info(owner) for owner in data["account_ids"] if owner != "hidden"}}

    monkeypatch.setattr(sso, "enabled", lambda: True)
    monkeypatch.setattr(sso, "call", lookup)
    # Public profiles and private records read different views of the same links.
    with solved_ac.store() as db:
        for owner, score in (("anna", 750), ("brad", 800), ("idle", 750), ("hidden", 900), ("admin", 1000)):
            db.execute("""INSERT INTO links (owner, account_key, handle, phase, consent, linked, checked, tier, score)
                          VALUES (?, ?, ?, 'active', ?, unixepoch(), unixepoch(), '실버 I', ?)""",
                       (owner, owner, owner, solved_ac.CONSENT, score))
    for order, field in (("overall", "zoj_rank"), ("solved", "rank"), ("solved_ac", "solved_ac_rank")):
        rows = client.get("/api/rankings?order=" + order).json()["items"]
        places = {r["handle"]: r["rank"] for r in rows}
        assert "hidden" not in places and "admin" not in places
        assert [(r["handle"], r["status_message"]) for r in rows if "status_message" in r] == [("anna", "매일 한 문제")]
        for row in rows:
            for key in ("avatar_url", "avatar_emoji"):
                assert row[key] == public_info(row["handle"]).get(key)
        if order != "solved_ac":
            assert places["idle"] == places["never"] == 4
        for owner in ("anna", "brad", "carl", "idle", "never"):
            data = client.get("/api/public/profiles/" + owner).json()
            assert data[field] == places.get(owner)
            assert data.get("status_message") == public_info(owner).get("status_message")
            with connect() as db:
                assert practice_records(db, owner, 24, 0)[field] == places.get(owner)
    profile = client.get("/api/public/profiles/anna").json()
    assert (profile["zoj_rank"], profile["rank"], profile["solved_ac_rank"]) == (1, 2, 2)


def test_service_account_is_not_a_competitor_or_a_public_profile(sharing, monkeypatch):
    client, _ = sharing
    another_problem(2)
    with connect() as db:
        insert(db, "a", account="admin")
        insert(db, "b", account="admin", problem=2)
        insert(db, "c", account="admin2")
    school = {"id": "11", "name": "학교", "kind": "university"}
    monkeypatch.setattr(solved_ac, "ranking_profiles", lambda: {
        name: {"score": score, "tier": "실버 I", "affiliations": [school]}
        for name, score in (("admin", 999), ("admin2", 700))
    })
    for order in ("overall", "zoj", "daily", "weekly", "monthly", "solved", "solved_ac"):
        page = client.get("/api/rankings", params={"order": order, "limit": 1}).json()
        assert page["total"] == 1
        assert [(item["handle"], item["rank"]) for item in page["items"]] == [("admin2", 1)]
    school_row = client.get("/api/rankings?order=schools").json()["items"][0]
    assert school_row["members"] == school_row["solved"] == 1
    assert client.get("/api/public/profiles/admin").status_code == 404
