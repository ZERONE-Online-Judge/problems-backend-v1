"""Read public contributions on demand. Retain only matching solved.ac problem numbers."""
import json
import time

from . import solved_ac as links, solved_provider as provider
from .config import settings

PAGE_SIZE = 20
REFRESH = 20
AUDIT = 86400


def status(db, owner, number):
    """Enqueue at most one scan per linked owner. Never block the statement on HTTP."""
    now = int(time.time())
    row = db.execute("SELECT * FROM contribution_checks WHERE owner=?", (owner,)).fetchone()
    if row is None or (not row["page"] and row["due"] <= now):
        db.execute("""INSERT INTO contribution_checks(owner,page,due)
            SELECT owner,1,? FROM links WHERE owner=? AND phase='active' AND consent=?
            ON CONFLICT(owner) DO UPDATE SET page=1,due=excluded.due
            WHERE page=0 AND due<=excluded.due""", (now, owner, links.CONSENT))
        row = db.execute("SELECT * FROM contribution_checks WHERE owner=?", (owner,)).fetchone()
    if not row:
        return {}
    if number in json.loads(row["confirmed"]) or number in json.loads(row["found"]):
        return {"contributed": True}
    # Bound statement refreshes while a large contribution history loads in the worker.
    if 1 <= row["page"] <= 5 and now - 30 <= row["due"] <= now:
        return {"checking": True}
    return {}


def read_page(handle, page):
    data = provider.request(f"users/{provider.segment(handle)}/contributions",
                            params={"sort": "recent", "page": page, "limit": PAGE_SIZE})
    items, total = data.get("items"), data.get("total")
    if (not isinstance(items, list) or len(items) > PAGE_SIZE or type(total) is not int or total < 0
            or data.get("page") != page or data.get("pageSize") != PAGE_SIZE):
        raise provider.Unavailable()
    numbers = []
    for item in items:
        problem = item.get("problem") if isinstance(item, dict) else None
        if not isinstance(problem, dict) or type(problem.get("problemId")) is not int:
            raise provider.Unavailable()
        numbers.append(problem["problemId"])
    return numbers, total


def refresh():
    """One page per worker tick. A failed read never clears earlier confirmations."""
    stamp = int(time.time())
    with links.store() as db:
        row = db.execute("""SELECT c.*,l.handle,l.remote_id FROM contribution_checks c
            JOIN links l USING(owner) WHERE c.page>0 AND c.due<=? AND l.phase='active'
            AND l.checked>=? AND l.consent=? ORDER BY c.due LIMIT 1""",
            (stamp, stamp - links.FRESH, links.CONSENT)).fetchone()
    if not row:
        return
    owner, page = row["owner"], row["page"]
    try:
        numbers, total = read_page(row["handle"], page)
    except provider.Unavailable as exc:
        with links.store() as db:
            db.execute("UPDATE contribution_checks SET due=? WHERE owner=? AND page=?",
                       (stamp + exc.retry_after, owner, page))
        if exc.rate_limited:
            raise
        return

    with links.store() as db:
        # Only the worker writes results. A concurrent unlink removes the whole cache.
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("""SELECT 1 FROM links WHERE owner=? AND remote_id=? AND handle=?
            AND consent=? AND phase='active'""", (owner, row["remote_id"], row["handle"], links.CONSENT)).fetchone():
            return
        found = set(json.loads(row["found"])) if page > 1 else set()
        found.update(remote for local, remote in db.execute("""SELECT number,remote_number FROM mapped_problems
            WHERE remote_number IN (SELECT value FROM json_each(?))""", (json.dumps(numbers),))
                     if settings.allows_solved_problem(local))
        more = len(numbers) == PAGE_SIZE and page * PAGE_SIZE < total and page < 10000
        if more and page == 1 and row["total"] == total and stamp - row["audited"] < AUDIT:
            # Recheck the newest votes between full scans without discarding older ones.
            found.update(json.loads(row["confirmed"]))
            db.execute("UPDATE contribution_checks SET page=0,due=?,confirmed=? WHERE owner=?",
                       (stamp + REFRESH, json.dumps(sorted(found)), owner))
        elif more:
            db.execute("UPDATE contribution_checks SET page=page+1,due=?,found=? WHERE owner=?",
                       (stamp, json.dumps(sorted(found)), owner))
        else:
            db.execute("""UPDATE contribution_checks SET page=0,due=?,confirmed=?,found='[]',total=?,audited=?
                        WHERE owner=?""", (stamp + REFRESH, json.dumps(sorted(found)), total, stamp, owner))
