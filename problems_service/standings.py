"""Shared visibility and competition ranking rules for profiles and leaderboards."""
import logging
import sqlite3

from fastapi import HTTPException

from . import solved_ac, sso, user_rating


def overall(rating, solved):
    return rating, solved


def public_profiles(db, owners):
    if not owners:
        return {}
    if not sso.enabled():
        return {row[0]: {"handle": row[1]} for row in db.execute("""
            SELECT account_id,author_handle FROM submissions WHERE author_handle IS NOT NULL
            ORDER BY created_at,id""")}
    # Resolve current handles in batches. Renamed, suspended or deleted users
    # must never be matched to a different user via a historical handle.
    profiles = {}
    for start in range(0, len(owners), 100):
        profiles.update(sso.call("public-profiles", {"account_ids": owners[start:start+100]})["profiles"])
    return profiles


def profile_ranks(db, owner, catalog, linked):
    """Resolve only potential outrankers, in one batch across all three metrics."""
    empty = {"rank": None, "zoj_rank": None, "solved_ac_rank": None}
    scores = dict(user_rating.practice_scores(db, catalog=catalog))
    mine = scores.get(owner)
    by_count, by_rating, by_partner = set(), set(), set()
    if mine:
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
        profiles = public_profiles(db, list(by_count | by_rating | by_partner))
    except HTTPException:
        # Do not invent ranks or take down the account menu during an SSO outage.
        return empty
    visible = {key for key, profile in profiles.items() if profile.get("handle")}
    return {
        "rank": 1 + len(visible & by_count) if mine else None,
        "zoj_rank": 1 + len(visible & by_rating) if mine else None,
        "solved_ac_rank": 1 + len(visible & by_partner) if partner else None,
    }
