"""ZOJ practice rating reconstructed from first solves at current public difficulty."""

from bisect import bisect_right
from heapq import heappush, heappushpop
from math import floor

from .difficulty import grade

# Each group is V through I. ZOJ has five Master ranks and no class bonus.
THRESHOLDS = (
    30, 60, 90, 120, 150,
    200, 300, 400, 500, 650,
    800, 950, 1100, 1250, 1400,
    1600, 1750, 1900, 2000, 2100,
    2200, 2300, 2400, 2500, 2600,
    2700, 2800, 2850, 2900, 2950,
    3000, 3100, 3200, 3300, 3400,
)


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
            if len(top) < 100:
                heappush(top, entry)
            else:
                base -= heappushpop(top, entry)[0]
        bonus = floor(250 * (1 - 0.9975 ** count) + 0.5)
        history[day] = base + bonus
    return {
        **standing(base + bonus), "base": base, "bonus": bonus,
        "top_ids": [-negative_id for _, negative_id in sorted(top, reverse=True)],
        "history": [{"date": day, "score": score} for day, score in history.items()],
    }
