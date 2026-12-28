"""Public metadata from the durable solved.ac change feed. No outbound requests."""
import json
import logging
import sqlite3
from typing import NamedTuple

from . import solved_provider
from .config import settings
from .solved_ac import store


class ProblemMetadata(NamedTuple):
    number: int
    remote_number: int
    level: int | None
    tags: list[str]


def path():
    return (settings.data_dir / "solved-ac.sqlite3").resolve()


def available():
    return bool(settings.solved_problem_ids and solved_provider.enabled() and path().is_file())


def rows(numbers=None) -> list[ProblemMetadata]:
    if not available():
        return []
    sql = "SELECT number,remote_number,level,tags FROM mapped_problems"
    args = ()
    if numbers is not None:
        sql += " WHERE number IN (SELECT value FROM json_each(?))"
        args = (json.dumps(numbers),)
    else:
        sql += " WHERE tags IS NOT NULL AND tags != '[]'"
    try:
        with store() as db:
            return [ProblemMetadata(n, remote, level, json.loads(tags or "[]"))
                    for n, remote, level, tags in db.execute(sql, args)
                    if settings.allows_solved_problem(n)]
    except (sqlite3.Error, ValueError):
        logging.getLogger(__name__).warning("Partner metadata unavailable")
        return []
