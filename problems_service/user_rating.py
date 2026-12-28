"""ZOJ practice rating reconstructed from first solves at current public difficulty."""

import json
import logging
import sqlite3
from bisect import bisect_right
from heapq import heappush, heappushpop
from math import floor
from typing import NamedTuple

from . import difficulty, solved_ac, statistics
from .db import connect
from .difficulty import grade

# Each group is V through I. ZOJ has five Master ranks and no class bonus.
TOP_LIMIT = 100
THRESHOLDS = (
    30, 60, 90, 120, 150,
    200, 300, 400, 500, 650,
    800, 950, 1100, 1250, 1400,
    1600, 1750, 1900, 2000, 2100,
    2200, 2300, 2400, 2500, 2600,
    2700, 2800, 2850, 2900, 2950,
    3000, 3100, 3200, 3300, 3400,
)


# Match the catalog's full-score rule even for an older non-AC receipt whose
# only failed cases were worth zero. Read its pinned scoring rules only then.
SOLVED = f"""CASE
    WHEN s.status = 'accepted' THEN 1
    WHEN s.score > 0 AND s.status IN {statistics.JUDGED_SQL} THEN COALESCE(s.score >= (
        SELECT NULLIF(SUM(json_extract(g.value, '$.points')), 0)
        FROM problem_revisions r, json_each(r.judge_spec, '$.subtasks') g
        WHERE r.id = s.problem_revision_id AND r.problem_id = s.problem_id
    ), 0)
    ELSE 0 END"""


def solve_bonus(count):
    return floor(250 * (1 - 0.9975 ** count) + 0.5)


def standing(score):
    level = bisect_right(THRESHOLDS, score)
    next_tier, next_score = None, None
    if not score:
        next_tier, next_score = "새싹", 1
    elif level < len(THRESHOLDS):
        next_tier, next_score = grade(level + 1), THRESHOLDS[level]
    return {
        "score": score,
        "tier": grade(level) or ("새싹" if score else "미배정"),
        "floor": THRESHOLDS[level - 1] if level else int(score > 0),
        "next_tier": next_tier,
        "next_score": next_score,
    }


def user_rating(solves):
    """One (KST date, level, problem_id) per distinct solve, in chronological order."""
    top = []
    history = {}
    base = bonus = 0
    for count, (day, level, problem_id) in enumerate(solves, 1):
        if level:
            # Break equal levels by smaller public problem number, independent of solve order.
            entry = (level, -problem_id)
            base += level
            if len(top) < TOP_LIMIT:
                heappush(top, entry)
            else:
                base -= heappushpop(top, entry)[0]
        bonus = solve_bonus(count)
        history[day] = base + bonus
    return {
        **standing(base + bonus), "base": base, "bonus": bonus,
        "top_ids": [-negative_id for _, negative_id in sorted(top, reverse=True)],
        "history": [{"date": day, "score": score} for day, score in history.items()],
    }


class PracticeScore(NamedTuple):
    solved: int
    rating: int
    period_solved: int = 0
    solved_before_period: bool = False


def practice_scores(db, owners=None, *, period=None):
    """Use the profile rules for both the leaderboard and per-page badges."""
    join, level, _ = difficulty.catalog_tiers(db)
    # Group before filtering by period. Resubmitting an old solution must
    # neither add a new solve nor displace a problem in the lifetime top 100.
    start, end = period or (None, None)
    params = {"owners": json.dumps(owners), "start": start, "end": end}
    scope = "s.account_id IN (SELECT value FROM json_each(:owners))" if owners is not None else "1"
    first = "MIN(s.created_at)" if period else "NULL"
    rows = db.execute(f"""
        WITH solves AS (
            SELECT s.account_id, s.problem_id, {first} AS first_solve
            FROM submissions s
            WHERE {scope}
              AND (s.status='accepted' OR s.score>0) AND ({SOLVED})
            GROUP BY s.account_id, s.problem_id
        ), ranked AS (
            SELECT s.account_id, s.first_solve, {level} AS level,
                   ROW_NUMBER() OVER (
                       PARTITION BY s.account_id ORDER BY {level} DESC, p.id
                   ) AS position
            FROM solves s JOIN publications p ON p.id=s.problem_id {join}
            WHERE p.status='approved'
        )
        SELECT account_id, COUNT(*), COALESCE(SUM(level) FILTER (WHERE position <= {TOP_LIMIT}), 0),
               COUNT(*) FILTER (WHERE first_solve >= :start AND first_solve < :end),
               MIN(first_solve) < :start
        FROM ranked GROUP BY account_id
    """, params)
    for owner, count, base, period_count, earlier in rows:
        yield owner, PracticeScore(count, base + solve_bonus(count), period_count, bool(earlier))


def account_badges(account_ids):
    """One grouped lookup for the visible accounts, without fetching full profiles."""
    owners = list({owner for owner in account_ids if owner})
    if not owners:
        return {}
    try:
        # catalog_tiers attaches a read-only snapshot. Keep it separate from
        # callers' write transactions and any existing catalog attachments.
        with connect() as db:
            tiers = dict.fromkeys(owners, standing(0)["tier"])
            for owner, score in practice_scores(db, owners):
                tiers[owner] = standing(score.rating)["tier"]
            badges = {owner: {"user_tier": tier} for owner, tier in tiers.items()}
            for owner, rating in solved_ac.public_ratings(owners).items():
                badges[owner] = {"user_tier": rating["tier"], "user_tier_source": "solved.ac"}
            return badges
    except sqlite3.Error:
        # A transient failure in the tier store should not block a submission.
        logging.getLogger(__name__).exception("User tiers unavailable")
        return {}


def account_tiers(account_ids):
    return {owner: badge["user_tier"] for owner, badge in account_badges(account_ids).items()}


def with_tier(item, owner, tiers=None):
    if owner and item.get("author_handle", True):
        if tiers is None:
            tiers = account_badges([owner])
        if owner in tiers:
            item.update(tiers[owner])
    return item


def tiered(rows, project, identity="author_account_id"):
    """Project a result page, joining on private account IDs before discarding them."""
    rows = list(rows)
    tiers = account_badges(row[identity] for row in rows)
    return [with_tier(project(row), row[identity], tiers) for row in rows]
