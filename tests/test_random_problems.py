import json

import pytest

from problems_service import catalog_algorithms, sso
from problems_service.db import connect
from test_practice_filters import insert
from test_revisions import problem
from test_submission_sharing import another_problem, sharing

PATH = "/api/public/problems/random"


@pytest.fixture
def random_catalog(sharing, monkeypatch):
    browser, _ = sharing
    for pid in range(2, 6):
        another_problem(pid)
    with connect() as db:
        for pid, level, tags in [(1, "실버 V", ["math"]), (2, "골드 I", ["dp"]),
                                 (3, "실버 II", ["math", "dp", "strings"]),
                                 (4, None, []), (5, "골드 I", ["math", "dp"])]:
            db.execute("""UPDATE publications SET document=json_set(document,'$.difficulty',?,
                          '$.algorithm_ids',json(?)),title=? WHERE id=?""",
                       (level, json.dumps(tags), f"Example {pid}", pid))
        insert(db, "first", 1)
        insert(db, "second", 1)
        insert(db, "tried", 2, status="wrong_answer")
        insert(db, "other", 2, "reader")
        insert(db, "hidden", 5)
        db.execute("UPDATE publications SET status='pending' WHERE id=5")
        db.execute("UPDATE submissions SET author_handle='previous'")
    monkeypatch.setattr(catalog_algorithms, "partner_tags", lambda: {1: ["dp"]})
    monkeypatch.setattr(sso, "call", lambda action, data: {
        "handle": "current", "account_id": "author", "suspended": data["handle"] == "blocked"
    })
    return browser


def test_random_sample_covers_the_full_public_catalog(random_catalog):
    def get(**params):
        r = random_catalog.get(PATH, params=params)
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
        data = r.json()
        ids = {int(row["id"]) for row in data["items"]}
        assert len(ids) == len(data["items"]) == min(params.get("count", 1), data["total"])
        return ids, data["total"]

    assert get()[1] == 4
    assert get(count=2)[1] == 4
    assert get(count=1000) == ({1, 2, 3, 4}, 4)
    assert get(count=10, min_tier=6, max_tier=15) == ({1, 2, 3}, 3)
    assert get(count=10, min_tier=15) == ({2}, 1)
    assert get(count=10, max_tier=6) == ({1}, 1)
    assert get(q="Example 4") == ({4}, 1)
    assert get(q="absent") == (set(), 0)
    assert get(count=3, include_tags="math,dp") == ({1, 3}, 2)
    assert get(count=10, include_tags="math,dp", tag_mode="any", exclude_tags="strings") == ({1, 2}, 2)
    assert random_catalog.get("/api/problems?exclude_algorithm=dp,strings").json()["total"] == 1
    assert get(count=10, exclude_tags="dp,strings") == ({4}, 1)
    assert get(count=10, handle="current") == ({2, 3, 4}, 3)
    assert get(count=10, handle="current", status="solved") == ({1}, 1)
    assert get(count=10, handle="current", status="unsolved", include_tags="dp", exclude_tags="strings",
               min_tier=6, max_tier=15) == ({2}, 1)


def test_invalid_filters_and_private_accounts(random_catalog):
    for handle in ("admin", "previous", "blocked"):
        assert random_catalog.get(PATH, params={"handle": handle}).status_code == 404
    for params in ({"count": 0}, {"count": 1001}, {"max_tier": 36}, {"min_tier": 0},
                   {"min_tier": 3, "max_tier": 2}, {"include_tags": "missing_tag"}, {"exclude_tags": "bad"},
                   {"include_tags": "dp", "exclude_tags": "dp"}, {"status": "unsolved"},
                   {"status": "attempted", "handle": "current"}, {"tag_mode": "none"}):
        assert random_catalog.get(PATH, params=params).status_code == 422


def test_search_uses_random_pool_before_sorting_and_paging(random_catalog):
    path = "/api/public/problems/search"
    params = dict(q="Example", min_tier=6, max_tier=15, include_tags="dp", exclude_tags="strings")
    pool = random_catalog.get(PATH, params={**params, "count": 10}).json()
    assert {p["id"] for p in pool["items"]} == {"1", "2"}
    for offset, pid in enumerate(("2", "1")):
        page = random_catalog.get(path, params={**params, "sort": "difficulty_desc", "limit": 1, "offset": offset})
        assert page.headers["cache-control"] == "no-store"
        assert page.json()["total"] == pool["total"] == 2
        assert [p["id"] for p in page.json()["items"]] == [pid]
    for status, pid in (("solved", "1"), ("unsolved", "2")):
        page = random_catalog.get(path, params={**params, "handle": "current", "status": status})
        assert [p["id"] for p in page.json()["items"]] == [pid]
    assert random_catalog.get(path, params={"q": "2"}).json()["total"] == 1
    assert random_catalog.get(path, params={"q": "%"}).json()["total"] == 0
    assert random_catalog.get(path, params={"sort": "unknown"}).status_code == 422


def test_search_expression_precedence_and_catalog_filters(random_catalog):
    with connect() as db:
        db.executemany("UPDATE publications SET title=? WHERE id=?", [
            ("최단 경로 그래프", 1), ("그래프 최단 경로 연습", 2), ("트리 최단 긴 경로", 3),
            ("A+B", 4), ("최단 경로 그래프", 5)])
        db.execute("""UPDATE publications SET document=json_set(document,'$.statement',?)
                      WHERE id=1""", ('<!--ZOJ_META:{"hidden":"private"}-->Two words here',))

    def ids(q, **filters):
        params = dict(q=q, **filters)
        page = random_catalog.get("/api/public/problems/search", params=params)
        assert page.status_code == 200, page.text
        result = {int(row["id"]) for row in page.json()["items"]}
        params.pop("sort", None)
        sample = random_catalog.get(PATH, params={**params, "count": 1000})
        assert {int(row["id"]) for row in sample.json()["items"]} == result
        return result

    assert ids('"최단 경로" (그래프 OR 트리) -연습') == {1}
    assert ids("최단   경로 -그래프") == {3}
    assert ids('intitle:"최단 경로" OR 트리 AND 연습') == {1, 2}
    assert ids('title:A+B | id:1..2') == {1, 2, 4}
    assert ids('-(연습 OR 트리) -tier:미정') == {1}
    assert ids('tag:수학 tag:"다이나믹 프로그래밍" -tag:strings') == {1}
    assert ids('tier:실버..골드 -tag:math') == {2}
    assert ids('tier:"실버 II"') == {3}
    assert ids('tier:>=6 tier:<골드', sort="difficulty_asc") == {1, 3}
    assert ids('tier:6..15', min_tier=8, max_tier=12) == {3}
    assert ids("id:1 OR id:2", handle="current", status="solved") == {1}
    assert ids("id:..3 -id:>=2") == {1}
    assert ids("id:2.. -tier:골드") == {3, 4}
    assert ids('intext:"two words"') == {1}
    assert not ids("text:private")
    assert not ids('"OR"')
    assert not ids('"%"')


@pytest.mark.parametrize("q", [
    '"unterminated', "()", "(", "test)", "dp OR", "AND", "a AND OR b", "foo:bar", "tag:unknown",
    "tier:36", "tier:10..1", "tier:..", "id:0", "id:>9223372036854775807", "a " * 25, "(((((((1)))))))",
])
def test_query_errors(random_catalog, q):
    result = random_catalog.get(PATH, params={"q": q})
    assert result.status_code == 422 and result.json()["detail"]["code"].startswith("query_")
