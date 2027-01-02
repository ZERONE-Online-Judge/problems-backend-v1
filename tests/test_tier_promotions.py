from concurrent.futures import ThreadPoolExecutor

from problems_service.db import connect
from problems_service.workspace import init_workspace
from test_practice_filters import insert
from test_revisions import problem
from test_submission_sharing import another_problem, headers, sharing


CLAIM = "/api/me/tier-promotion"
PROFILE = "/api/auth/general/problems-id"


def test_first_promotion_is_private_and_claimed_once_across_devices(sharing):
    client, _ = sharing
    init_workspace()
    assert client.post(CLAIM).status_code == 401
    assert client.post(CLAIM, headers=headers("author")).json() == {"promotion": None}
    with connect() as db:
        insert(db, "first")
        insert(db, "repeat")
    assert client.post(CLAIM, headers=headers("reader"), json={"account_id": "author"}).json() == {"promotion": None}
    for _ in range(2):
        assert client.get(PROFILE, headers=headers("author")).json()["data"]["tier_promotion_pending"]
    with ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(lambda _: client.post(CLAIM, headers=headers("author")), range(4)))
    awarded = [r.json()["promotion"] for r in responses if r.json()["promotion"]]
    assert len(awarded) == 1 and awarded[0]["tier"] == "새싹"
    assert awarded[0]["previous_tier"] == "미배정"
    assert all(r.headers["cache-control"] == "private, no-store" for r in responses)
    assert "tier_promotion_pending" not in client.get(PROFILE, headers=headers("author")).json()["data"]


def test_existing_tier_is_seeded_once_and_repromotion_is_silent(sharing):
    client, _ = sharing
    another_problem(2)
    with connect() as db:
        db.execute("UPDATE publications SET document=json_set(document,'$.difficulty','루비 I')")
        insert(db, "initial")
    init_workspace()

    def claim():
        return client.post(CLAIM, headers=headers("author")).json()["promotion"]

    assert claim() is None  # 31 points, already Bronze V at rollout
    with connect() as db:
        insert(db, "second", 2)
    init_workspace()
    assert claim() == {"previous_tier": "브론즈 V", "tier": "브론즈 IV", "score": 61}
    for status in ["wrong_answer", "accepted"]:
        with connect() as db:
            db.execute("UPDATE submissions SET status=? WHERE id='second'", (status,))
        assert claim() is None
    with connect() as db:
        insert(db, "other", 1, "reader")
        insert(db, "another", 2, "reader")
    # Skipping several thresholds produces a single celebration at the new tier.
    assert client.post(CLAIM, headers=headers("reader")).json()["promotion"] == {
        "previous_tier": "미배정", "tier": "브론즈 IV", "score": 61,
    }
    assert client.post(CLAIM, headers=headers("reader")).json()["promotion"] is None
