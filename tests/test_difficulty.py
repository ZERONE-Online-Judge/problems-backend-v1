from typing import get_args

import pytest

from problems_service import difficulty, difficulty_admin
from problems_service.db import connect
from problems_service.publications import CatalogSort
from problems_service.seed_difficulties import seed
from test_management import setup, BASE
from test_revisions import problem
from test_submission_sharing import sharing, create, finish, headers

PROBLEM = "/api/problems/1"
URL = PROBLEM + "/difficulty-vote"
SEED = dict(id=1, title="Original", revision=1, level=12, grade="골드 IV",
            relation="동일 문제 추정", basis="백준 대조", boj=123, bojLevel=12)


def cast(browser, **changes):
    body = dict(action="rate", version=0, revision=1, baseline=12, target=13)
    return browser.put(URL, headers=headers("reader"), json={**body, **changes})


def test_seed_idempotent_and_verified(sharing):
    browser, _ = sharing
    difficulty.init_difficulty()
    for changes in [dict(title="Changed"), dict(revision=2), dict(bojLevel=13), dict(level=36)]:
        with pytest.raises(ValueError):
            seed([{**SEED, **changes}], apply=True)
    with pytest.raises(ValueError):
        seed([SEED, SEED], apply=True)
    assert seed([SEED])["new"] == 1
    assert browser.get(PROBLEM).json()["difficulty"] is None
    provisional = dict(SEED, basis="풀이 검토", relation="유사·변형")
    assert seed([provisional], apply=True)["provisional"] == 1
    assert seed([provisional], apply=True)["new"] == 0
    with pytest.raises(ValueError):
        seed([SEED], apply=True)
    for data in (browser.get(PROBLEM).json(), browser.get("/api/problems").json()["items"][0]):
        assert data["difficulty"] == "골드 IV" and data["difficulty_provisional"]
        assert "boj" not in data and "difficulty_vote" not in data


def test_local_votes_retired_even_when_partner_is_disabled(sharing):
    browser, _ = sharing
    difficulty.init_difficulty()
    seed([SEED], apply=True)
    assert browser.put(URL, json={}).status_code == 401
    finish(create(browser, "reader")["id"])
    for action in ("rate", "skip", "withdraw"):
        assert cast(browser, action=action).status_code == 410
    question = browser.get(PROBLEM, headers=headers("reader")).json()
    assert "difficulty_vote" not in question and "solved_contribution" not in question
    assert question["difficulty"] == "골드 IV"
    with connect() as db:
        report = difficulty_admin.detail(db, 1, 20, 0)
        assert not report["distribution"] and not report["events"]
        assert difficulty_admin.listing(db, "00001", "confirmed", "rated", "votes", 20, 0)["totals"]["votes"] == 0


def test_report_requires_content_permission(setup):
    browser,access,*_ = setup
    difficulty.init_difficulty()
    seed([SEED],apply=True)
    path = BASE + "/difficulty"
    assert browser.get(path+"?state=provisional").json()["data"]["total"] == 0
    assert browser.get(path+"?q=00001").json()["data"]["items"][0]["boj"] == 123
    assert browser.get(path+"/1").json()["data"]["events"] == []
    assert browser.get(path+"/2").status_code == 404
    access["permissions"] = {"problems.judge.view"}
    assert browser.get(path).status_code == browser.get(path+"/1").status_code == 403


def test_catalog_difficulty_is_global_stable_and_shared_with_random(sharing):
    from test_submission_sharing import another_problem
    client, _ = sharing
    difficulty.init_difficulty()
    for pid in range(2, 8):
        another_problem(pid)
    with connect() as db:
        db.execute("""UPDATE publications SET title='Test '||id,document=json_set(document,
            '$.difficulty', CASE id WHEN 1 THEN '실버 IV' WHEN 3 THEN 'diamond 1' END,
            '$.algorithm_ids',json('["dp"]'))""")
        db.execute("UPDATE publications SET status='pending' WHERE id=7")
        db.execute("UPDATE publications SET reviewed_at=CASE id WHEN 2 THEN '2026-05-02' ELSE '2026-05-01' END")
    with difficulty.store(write=True) as db:
        db.executemany("INSERT INTO tier_assignments VALUES(?,1,?,?,'모델','',NULL,'now')",
                       [(1,12,1),(2,3,0),(5,12,0),(6,35,1),(7,13,0)])
    def page(query):
        result = client.get('/api/problems?'+query,headers=headers('reader'))
        assert result.status_code == 200, result.text
        data = result.json()
        return data["total"], [int(r["id"]) for r in data["items"]]
    assert page('') == (6,[1,2,3,4,5,6])
    assert page('sort=number_desc') == (6,[6,5,4,3,2,1])
    assert page('sort=number_desc&offset=2&limit=2') == (6,[4,3])
    assert page('sort=latest') == (6,[2,6,5,4,3,1])
    assert page('sort=difficulty_asc') == (6,[2,1,5,3,6,4])
    assert page('sort=difficulty_desc') == (6,[6,3,1,5,2,4])
    assert page('sort=difficulty_desc&limit=2&offset=2') == (6,[1,5])
    assert page('min_level=12&max_level=12&algorithm=dp') == (2,[1,5])
    assert page('min_level=25') == (2,[3,6])
    assert page('max_level=3') == (1,[2])
    assert page('min_level=0&max_level=0') == (1,[4])
    for sort in get_args(CatalogSort):
        query = 'min_level=3&max_level=12&sort=' + sort
        count, found = page(query)
        assert count == 3 and set(found) == {1, 2, 5}, sort
        assert page(query + '&offset=1&limit=1') == (count, found[1:2]), sort
    finish(create(client,"reader")["id"])
    conditions = '?state=solved&min_level=12&max_level=13&q=Test&algorithm=dp'
    assert page(conditions[1:]) == (1,[1])
    assert client.get('/api/problems/random'+conditions,headers=headers('reader')).json()=={'id':'1'}
    assert client.get('/api/problems/random?min_level=13&max_level=13').status_code==404
    assert client.get('/api/problems/random?state=marked').status_code==401
    for query in ('min_level=-1','max_level=36','min_level=6&max_level=4','min_level=0&max_level=5'):
        assert client.get('/api/problems?'+query).status_code==422


def test_catalog_rank_fallback_without_assignments(sharing):
    client, _ = sharing
    with connect() as db:
        db.execute("""UPDATE publications SET document=json_set(document,'$.difficulty','platinum III')""")
    assert client.get('/api/problems?sort=difficulty_asc&min_level=18&max_level=18').json()['total']==1
    assert client.get('/api/problems?max_level=17').json()['total']==0
