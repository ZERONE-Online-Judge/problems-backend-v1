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


def test_solver_only_pinned_full_score_and_one_current_vote(sharing):
    browser, users = sharing
    difficulty.init_difficulty()
    seed([SEED], apply=True)
    assert browser.put(URL, json={}).status_code == 401
    assert cast(browser).status_code == 403
    attempt = create(browser,"reader")
    finish(attempt["id"],"wrong_answer",80)
    assert cast(browser).status_code == 403
    finish(attempt["id"],"wrong_answer",100)
    question = browser.get(PROBLEM, headers=headers("reader")).json()
    assert question["difficulty_vote"]["first_submission_id"] == attempt["id"]
    assert not question.get("difficulty_provisional")
    for bad in (0, 36, True, "1", None):
        assert cast(browser,target=bad).status_code == 422
    assert cast(browser,baseline=11).status_code == cast(browser,revision=2).status_code == 409
    assert cast(browser).json()["version"] == 1
    assert cast(browser,target=14).status_code == 409
    assert cast(browser,version=1).json()["version"] == 1
    assert cast(browser,version=1,target=9).json()["version"] == 2
    with connect() as db:
        stats = difficulty_admin.detail(db,1,20,0)
        assert stats["distribution"] == [dict(level=9,grade="실버 II",count=1)]
        assert stats["problem"]["votes"] == stats["problem"]["easier"] == 1
        assert stats["total"] == 2 and stats["events"][0]["previous"] == 13
        assert "reader" not in str(stats)
        totals = difficulty_admin.listing(db,"00001","confirmed","rated","votes",20,0)["totals"]
        assert totals["confirmed"] == totals["votes"] == totals["voters"] == totals["edits"] == 1
    assert browser.get(PROBLEM).json()["difficulty"] == "골드 IV"
    assert "difficulty_vote" not in browser.get(PROBLEM, headers=headers("other")).json()
    assert cast(browser,action="withdraw",version=2,target=None).json()["state"] == "withdrawn"
    with connect() as db:
        assert difficulty_admin.detail(db,1,1,0)["distribution"] == []
        db.execute("UPDATE publications SET reviewer_id='reader'")
    assert cast(browser,version=3).status_code == 403


def test_unassigned_skip_and_rate_later(sharing):
    browser,_ = sharing
    difficulty.init_difficulty()
    finish(create(browser,"reader")["id"])
    assert cast(browser,action="skip",baseline=None,target=None).json()["state"] == "skipped"
    assert cast(browser,version=1,baseline=None,target=35).json()["state"] == "rated"
    with connect() as db:
        assert difficulty_admin.detail(db,1,20,0)["problem"]["direct"] == 1
    assert browser.get(PROBLEM).json()["difficulty"] is None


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
