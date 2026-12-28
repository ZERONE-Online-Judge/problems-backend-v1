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
