"""Public statistics over completed submissions with a judge verdict."""

from datetime import datetime, timedelta, timezone


JUDGED_VERDICTS = (
    "accepted", "wrong_answer", "runtime_error", "time_limit_exceeded",
    "memory_limit_exceeded", "output_limit_exceeded",
)
JUDGED_SQL = "(" + ", ".join(f"'{status}'" for status in JUDGED_VERDICTS) + ")"

RECENT = f"""
WITH recent AS (
    SELECT problem_id, COUNT(*) AS recent_submission_count,
           COUNT(*) FILTER (WHERE status = 'accepted') AS recent_accepted_count,
           COUNT(DISTINCT account_id) AS recent_attempted_count
    FROM submissions
    WHERE created_at BETWEEN ? AND ? AND status IN {JUDGED_SQL}
    GROUP BY problem_id
)
"""


def window(days: int) -> tuple[str, str]:
    end = datetime.now(timezone.utc)
    return ((end - timedelta(days=days)).isoformat(), end.isoformat())


def acceptance_rate(submission_count: int, accepted_count: int) -> float | None:
    return round(100 * accepted_count / submission_count, 2) if submission_count else None


def problem_statistics(db, problem_ids) -> dict:
    if not problem_ids:
        return {}
    placeholders = ", ".join("?" for _ in problem_ids)
    rows = db.execute(
        f"""
        SELECT problem_id, COUNT(*) AS submission_count,
               COUNT(*) FILTER (WHERE status = 'accepted') AS accepted_count,
               COUNT(DISTINCT account_id) AS attempted_count,
               COUNT(DISTINCT account_id) FILTER (WHERE status = 'accepted') AS solved_count
        FROM submissions
        WHERE problem_id IN ({placeholders}) AND status IN {JUDGED_SQL}
        GROUP BY problem_id
        """,
        tuple(problem_ids),
    )
    return {
        row["problem_id"]: {key: row[key] for key in (
            "submission_count", "accepted_count", "attempted_count", "solved_count",
        )}
        for row in rows
    }


def verdict_counts(db, problem_id: int) -> dict:
    rows = db.execute(
        f"SELECT status, COUNT(*) FROM submissions WHERE problem_id = ? AND status IN {JUDGED_SQL} GROUP BY status",
        (problem_id,),
    )
    return dict.fromkeys(JUDGED_VERDICTS, 0) | dict(rows)
