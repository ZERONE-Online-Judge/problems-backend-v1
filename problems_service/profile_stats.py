"""Public practice statistics. Keep source code and private judge data out of the projection."""

import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from itertools import islice

from . import difficulty, publications, statistics
from .submissions import LANGUAGE_FAMILIES
from .user_rating import user_rating

# Compile errors count as submissions, but queue entries and infrastructure failures do not.
ATTEMPTS = f"""
    FROM submissions s JOIN publications p ON p.id = s.problem_id
    WHERE s.account_id = :owner AND p.status = 'approved'
      AND (s.status IN {statistics.JUDGED_SQL} OR s.status = 'compile_error')
"""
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
FAMILIES = json.dumps({lang: family for family, versions in LANGUAGE_FAMILIES.items() for lang in versions})
KST = timezone(timedelta(hours=9))


def _rank(db, solved):
    if not solved:
        return None
    # Ranks are shared for ties. A single accepted problem counts once per account.
    return db.execute(f"""
        SELECT 1 + COUNT(*) FROM (
            SELECT s.account_id FROM submissions s JOIN publications p ON p.id=s.problem_id
            WHERE p.status='approved' AND (s.status='accepted' OR s.score > 0) AND ({SOLVED})
            GROUP BY s.account_id HAVING COUNT(DISTINCT s.problem_id) > ?
        )""", (solved,)).fetchone()[0]


def _problem_history(db, params, join, level):
    # Only numbers and solve dates are needed to rank the problems. Do not
    # fetch titles or parse large statements for the rest of the user's history.
    return db.execute(f"""
        WITH attempts AS (
            SELECT s.problem_id, MIN(s.created_at) FILTER (WHERE {SOLVED}) AS solved_at,
                   MAX(s.created_at) AS attempted_at
            {ATTEMPTS} GROUP BY s.problem_id
        )
        SELECT date(a.solved_at, '+9 hours'),
               CASE WHEN a.solved_at IS NOT NULL THEN {level} END, p.id
        FROM attempts a JOIN publications p ON p.id=a.problem_id {join}
        ORDER BY COALESCE(a.solved_at, a.attempted_at), p.id
    """, params)


def _public_problems(db, ids, join):
    if not ids:
        return {}
    # Reuse the same attached assignment snapshot as the rating calculation.
    rank = "rating.level" if join else "NULL"
    provisional = "json_type(p.document, '$.difficulty_provisional')='true'"
    if join:
        provisional = f"COALESCE(rating.provisional,{provisional})"
    rows = db.execute(f"""
        SELECT p.id, p.title, {rank}, {provisional},
               CASE WHEN {rank} IS NULL THEN json_extract(p.document, '$.difficulty') END
        FROM publications p {join}
        WHERE p.status='approved' AND p.id IN (SELECT value FROM json_each(?))
    """, (json.dumps(list(ids)),))
    return {
        pid: {"id": str(pid), "title": title,
              **publications.difficulty_fields(difficulty.grade(level) or raw, bool(provisional))}
        for pid, title, level, provisional, raw in rows
    }


def streaks(solve_days, today):
    """Only a problem's first full solve earns a day. The current day is still open."""
    last = None
    current = longest = 0
    for day in solve_days:
        if day is None:
            continue
        value = date.fromisoformat(day)
        if value > today:
            break
        current = current + 1 if last and (value - last).days == 1 else 1
        longest = max(longest, current)
        last = value
    if last and (today - last).days > 1:
        current = 0
    return {"current": current, "longest": longest}


def profile_stats(db, owner, limit, offset, unsolved_offset, problems_only=False):
    params = {"owner": owner, "limit": limit, "families": FAMILIES}
    join, level = difficulty.catalog_tiers(db)
    solves, remaining = [], []
    for day, rank, pid in _problem_history(db, params, join, "NULL" if problems_only else level):
        if day:
            solves.append((day, rank, pid))
        else:
            remaining.append(pid)

    solved_page = [pid for _, _, pid in islice(reversed(solves), offset, offset + limit)]
    unsolved_page = list(islice(reversed(remaining), unsolved_offset, unsolved_offset + limit))
    rating = {} if problems_only else user_rating(solves)
    top = rating.pop("top_ids", [])
    items = _public_problems(db, set(solved_page + unsolved_page + top), join)
    pages = {
        "solved_count": len(solves), "problems": [items[pid] for pid in solved_page],
        "unsolved_count": len(remaining), "unsolved_problems": [items[pid] for pid in unsolved_page],
    }
    if problems_only:
        return pages

    history = Counter(day for day, _, _ in solves)

    # Group in SQLite: even a very active player has at most one activity row per day.
    verdicts = dict(db.execute(f"""
        SELECT CASE WHEN {SOLVED} THEN 'accepted'
                    WHEN s.score > 0 AND s.status <> 'compile_error' THEN 'partial'
                    ELSE s.status END AS verdict, COUNT(*)
        {ATTEMPTS} GROUP BY verdict
    """, params))
    languages = db.execute(f"""
        WITH attempts AS (
            SELECT s.problem_id, s.language, ({SOLVED}) AS solved {ATTEMPTS}
        )
        SELECT COALESCE(f.value, 'other') AS family, COUNT(*) AS submission_count,
               SUM(a.solved) AS accepted_count,
               COUNT(DISTINCT a.problem_id) FILTER (WHERE a.solved) AS solved_count
        FROM attempts a LEFT JOIN json_each(:families) f ON a.language=f.key
        GROUP BY family ORDER BY submission_count DESC, family
    """, params)
    today = datetime.now(KST).date()
    activity = db.execute(f"""
        SELECT date(s.created_at, '+9 hours') AS day, COUNT(*) {ATTEMPTS}
        GROUP BY day HAVING day IS NOT NULL ORDER BY day
    """, params)
    return {
        **pages, "rank": _rank(db, len(solves)),
        "rating": {**rating, "top_problems": [items[pid] for pid in top]},
        "submission_count": sum(verdicts.values()), "verdict_counts": verdicts,
        "languages": [dict(row) for row in languages],
        "activity": [{"date": day, "submissions": count, "solved": history.get(day, 0)}
                     for day, count in activity],
        "today": today.isoformat(), "streak": streaks(history, today),
    }
