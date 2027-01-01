"""Single-owner dispatch lifecycle, shared by legacy API and the worker."""
import asyncio
from contextlib import asynccontextmanager, closing
import fcntl
import hashlib
import json
import sqlite3

from .config import settings
from .archive_storage import archive_directory


def database_signature(connection):
    rows = connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def verify_database(expected=None):
    # mode=ro also rejects a missing database instead of creating an empty one.
    path = (settings.data_dir / "problems.sqlite3").resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        actual = database_signature(connection)
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='submissions'").fetchone():
            raise RuntimeError("Problems database has not been initialized")
        if expected is not None and actual != expected:
            raise RuntimeError("Problems database schema does not match the staged release")
    return actual


@asynccontextmanager
async def background():
    archive_directory()
    from . import management, rejudging, solved_ac, solved_provider, solved_sync, submissions
    from .db import init_db
    from .workspace import init_workspace
    from .difficulty import init_difficulty
    from .temporary_workspaces import recover

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with (settings.data_dir / ".dispatch.lock").open("a") as lock:
        # Never let two release colors dispatch or run startup recovery together.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("A Problems dispatcher is already running") from exc
        await asyncio.to_thread(init_db)
        await asyncio.to_thread(init_workspace)
        await asyncio.to_thread(init_difficulty)
        await asyncio.to_thread(recover)
        dispatchers = [submissions.dispatch, management.dispatch, rejudging.dispatch]
        if solved_provider.enabled():
            await asyncio.to_thread(solved_ac.initialize)
            dispatchers.append(solved_sync.dispatch)
        stop = asyncio.Event()
        tasks = [asyncio.create_task(dispatch(stop)) for dispatch in dispatchers]
        try:
            yield
        finally:
            stop.set()
            # A dispatch can be awaiting a thread processing an existing job.
            # Do not cancel it or release ownership until that operation finishes.
            await asyncio.gather(*tasks)
