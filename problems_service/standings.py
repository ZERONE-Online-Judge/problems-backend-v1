"""Shared visibility and competition ranking rules for profiles and leaderboards."""
import logging
import sqlite3

from fastapi import HTTPException

from . import solved_ac, sso, user_rating
from .operator_badges import SERVICE_HANDLE


def overall(rating, solved):
    return rating, solved


def public_profiles(db, owners=None):
    """None requests the full ranking roster, including accounts with no submissions."""
    if owners is not None and not owners:
        return {}
    if not sso.enabled():
        profiles = {row[0]: {"handle": row[1]} for row in db.execute("""
            SELECT s.account_id,s.author_handle FROM submissions s JOIN publications p ON p.id=s.problem_id
            WHERE p.status='approved' AND s.author_handle IS NOT NULL
            ORDER BY s.created_at,s.id""")}
    elif owners is None:
        profiles = {}
        after = ""
        while True:
            page = sso.call("ranking-profiles", {"after": after})
            profiles.update(page["profiles"])
            if not page.get("next"):
                break
            after = page["next"]
    else:
        # Resolve current handles in batches. Renamed, suspended or deleted users
        # must never be matched to a different user via a historical handle.
        profiles = {}
        for start in range(0, len(owners), 100):
            profiles.update(sso.call("public-profiles", {"account_ids": owners[start:start+100]})["profiles"])
    return {owner: profile for owner, profile in profiles.items() if profile.get("handle") != SERVICE_HANDLE}


def profile_ranks(db, owner, catalog, linked):
    """Resolve the user and potential outrankers across all three metrics."""
    empty = {"rank": None, "zoj_rank": None, "solved_ac_rank": None}
    scores = dict(user_rating.practice_scores(db, catalog=catalog))
    mine = scores.get(owner, user_rating.PracticeScore(0, 0))
    by_count, by_rating, by_partner = set(), set(), set()
    key = overall(mine.rating, mine.solved)
    for other, score in scores.items():
        if score.solved > mine.solved:
            by_count.add(other)
        if overall(score.rating, score.solved) > key:
            by_rating.add(other)
    partner = None
    if linked:
        try:
            partners = solved_ac.ranking_profiles()
            partner = partners.get(owner)
            if partner:
                by_partner = {other for other, row in partners.items() if row["score"] > partner["score"]}
        except sqlite3.Error:
            logging.getLogger(__name__).exception("Partner ranks unavailable")

    try:
        profiles = public_profiles(db, list(by_count | by_rating | by_partner | {owner}))
    except HTTPException:
        # Do not invent ranks or take down the account menu during an SSO outage.
        return empty
    visible = {key for key, profile in profiles.items() if profile.get("handle")}
    if owner not in visible and sso.enabled():
        return empty
    return {
        "rank": 1 + len(visible & by_count) if owner in visible else None,
        "zoj_rank": 1 + len(visible & by_rating) if owner in visible else None,
        "solved_ac_rank": 1 + len(visible & by_partner) if partner else None,
    }
