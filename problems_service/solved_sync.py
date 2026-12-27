"""Single dispatcher. Only export judged, public workbook data after an opt-in."""
import asyncio
from datetime import datetime, timezone
import json
import logging
import time

from . import difficulty, solved_ac as links, solved_catalog as catalog, solved_provider as provider, statistics
from .config import settings
from .db import connect
from .judge_catalog import MIGRATION_MAP, PROFILES
from .submission_sharing import maximum_score

BATCH = 100
REFRESH = 900


def sync_catalog():
    return catalog.sync_catalog(BATCH)


def timestamp(value):
    return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def language(name):
    profile = PROFILES.get(MIGRATION_MAP.get(name, name))
    if not profile:
        return None
    kind = profile["monacoLanguage"]
    family = {"python": "py", "javascript": "js", "typescript": "js"}.get(kind, kind)
    return {"family": family, "name": profile["label"]}


def current_scores(owner):
    with links.store() as db:
        published = {r["number"]: r for r in db.execute(
            "SELECT number,revision,full_score FROM catalog WHERE sent>0") if settings.allows_solved_problem(r["number"])}
    best, pending = {}, set()
    with connect() as db:
        # Order ties by submission time, never by completion time or rejudge time.
        rows = db.execute(f"""
            SELECT p.id, p.current_revision_id, p.digest, p.title, s.created_at, s.language,
              s.status, s.score, CASE WHEN s.score>0 AND s.status!='accepted'
                THEN json_extract(r.judge_spec, '$.subtasks') END AS pinned
            FROM submissions s JOIN publications p ON p.id=s.problem_id
            LEFT JOIN problem_revisions r ON r.id=s.problem_revision_id AND r.problem_id=p.id
            WHERE s.account_id=? AND p.status='approved'
              AND (s.status IN {statistics.JUDGED_SQL} OR s.status IN ('waiting','preparing','judging'))
            ORDER BY s.created_at, s.id
        """, (owner,))
        for row in rows:
            n = row["id"]
            if not settings.allows_solved_problem(n):
                continue
            entry = published.get(n)
            if (not entry or entry["revision"] != catalog.revision(row)
                    or row["status"] not in statistics.JUDGED_VERDICTS):
                pending.add(n)
                continue
            total = entry["full_score"]
            score = max(row["score"] or 0, 0)
            pinned = maximum_score({"subtasks": json.loads(row["pinned"])}) if row["pinned"] else None
            if row["status"] == "accepted" or (pinned and score >= pinned):
                score = total
            elif score and pinned != total:
                pending.add(n)
                continue
            submitted = timestamp(row["created_at"])
            if n not in best or best[n]["score"] < score:
                best[n] = {"problemId": str(n), "score": score, "language": language(row["language"]),
                           "firstAcceptedAt": submitted if score == total else None}
            best[n]["lastSubmittedAt"] = submitted
    return best, pending, published


def audit_standings(key):
    remote = {}
    for row in provider.pages(f"accounts/{provider.segment(key)}/standings", "standings"):
        problem_id = row.get("problemId")
        if not isinstance(problem_id, str) or not problem_id.isascii() or not problem_id.isdecimal():
            continue
        remote[int(problem_id)] = {k: row.get(k) for k in ("problemId", "score", "language",
                                                             "firstAcceptedAt", "lastSubmittedAt")}
        for field in ("firstAcceptedAt", "lastSubmittedAt"):
            if row.get(field):
                remote[int(problem_id)][field] = timestamp(row[field])
    return remote


def delta(owner, key, audit):
    remote = audit_standings(key) if audit else None
    best, pending, published = current_scores(owner)
    with links.store() as db:
        previous = {r["number"]: json.loads(r["payload"] or "null") for r in
                    db.execute("SELECT number,payload FROM standings WHERE owner=?", (owner,))}
        queued = {r["number"]: json.loads(r["payload"]) for r in
                  db.execute("SELECT number,payload FROM pending WHERE owner=?", (owner,))}
        refused = catalog.blocked(db, "standings", owner)
        if audit:
            # Keep discrepancies dirty across a restart, including remote-only records.
            for n in remote.keys() | previous.keys():
                if n in published and remote.get(n) != previous.get(n):
                    db.execute("""INSERT OR REPLACE INTO standings(owner,number,score,sent,payload)
                        VALUES(?,?,?,0,NULL)""", (owner, n, remote.get(n, {}).get("score") or 0))
                    previous[n] = None
            db.execute("UPDATE links SET audited=? WHERE owner=?", (int(time.time()), owner))
        changes = []
        as_of = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        for n in sorted((best.keys() | previous.keys() | queued.keys()) - pending - refused):
            if n not in published:
                continue
            item = best.get(n) or {"problemId": str(n), "score": None, "firstAcceptedAt": None,
                                   "lastSubmittedAt": None, "language": None}
            if n not in queued and previous.get(n) == item:
                continue
            payload = dict(item, accountId=key, asOf=as_of)
            if n in queued and dict(queued[n], asOf=as_of) == payload:
                payload = queued[n]  # Retry the identical state with the original clock.
            else:
                db.execute("INSERT OR REPLACE INTO pending VALUES(?,?,?)", (owner, n, json.dumps(payload)))
            changes.append(payload)
            if len(changes) == BATCH:
                break
    return changes, bool(pending or refused)


def send_scores(owner, changes):
    results = provider.write("standings", changes)
    with links.store() as db:
        for item, result in zip(changes, results):
            n = int(item["problemId"])
            if not catalog.acknowledged(db, "standings", owner, n, result):
                continue
            db.execute("DELETE FROM pending WHERE owner=? AND number=?", (owner, n))
            if item["score"] is None:
                db.execute("DELETE FROM standings WHERE owner=? AND number=?", (owner, n))
            else:
                data = {k: v for k, v in item.items() if k not in ("asOf", "accountId")}
                db.execute("INSERT OR REPLACE INTO standings(owner,number,score,sent,payload) VALUES(?,?,?,?,?)",
                           (owner, n, item["score"], int(time.time()), json.dumps(data)))


def votes(owner, key):
    if not difficulty.path().is_file():
        return []
    with links.store() as db:
        known = {r[0]: r[1] for r in db.execute("""SELECT s.number,c.version FROM standings s
            JOIN catalog p ON p.number=s.number LEFT JOIN contributions c ON c.number=s.number AND c.owner=s.owner
            WHERE s.owner=? AND s.score=p.full_score AND s.sent>0 AND p.sent>0""", (owner,))
                 if settings.allows_solved_problem(r[0])}
        skip = catalog.blocked(db, "contributions", owner)
    if not known:
        return []
    with connect() as db:
        eligible = {r[0] for r in db.execute("""SELECT id FROM publications WHERE status='approved'
                    AND id IN (SELECT value FROM json_each(?))""", (json.dumps(list(known)),))}
    with difficulty.store() as db:
        rows = db.execute("""SELECT problem_id, target, submitted_at, version FROM tier_votes
            WHERE account_id=? AND state='rated' AND target BETWEEN 1 AND 30 ORDER BY problem_id""", (owner,))
        result = []
        for n, level, date, version in rows:
            if n in eligible and n not in skip and known[n] != version:
                result.append((version, {"accountId": key, "problemId": str(n), "contributionId": f"{key}:{n}",
                                        "level": level, "tags": [], "contributedAt": timestamp(date)}))
                if len(result) == BATCH:
                    break
        return result


def send_votes(owner, batch):
    results = provider.write("contributions", [item for _, item in batch])
    with links.store() as db:
        for (version, item), result in zip(batch, results):
            n = int(item["problemId"])
            if catalog.acknowledged(db, "contributions", owner, n, result):
                db.execute("INSERT OR REPLACE INTO contributions VALUES(?,?,?)", (owner, n, version))


def reconcile(owner):
    stamp = int(time.time())
    with links.store() as db:
        link = db.execute("SELECT * FROM links WHERE owner=?", (owner,)).fetchone()
    if not link:
        return
    key = link["account_key"]
    if link["phase"] == "removing" or link["consent"] != links.CONSENT:
        links.withdraw(owner)
        provider.detach(key)
        links.forget(owner)
        return
    audit = stamp - link["audited"] >= catalog.DAY
    if (link["phase"] == "checking" or audit or link["refresh"]
            or not link["checked"] or stamp - link["checked"] >= REFRESH):
        profile = provider.verified(key, link["remote_id"])
        if not profile:
            if link["phase"] == "checking" and stamp - link["linked"] < 120:
                raise provider.Unavailable()
            links.forget(owner)
            return
        links.save_profile(owner, profile)
    if not settings.solved_problem_ids:
        with links.store() as db:
            db.execute("UPDATE links SET due=?, audited=?, synced=NULL, refresh=0, retry=0 WHERE owner=?",
                       (stamp + 300, stamp, owner))
        return
    changes, pending = delta(owner, key, audit)
    batch = [] if changes else votes(owner, key)
    if changes or batch:
        # Always check immediately before sending, even after a long paginated audit.
        profile = provider.verified(key, link["remote_id"])
        if not profile:
            links.forget(owner)
            return
        links.save_profile(owner, profile)
        if changes:
            send_scores(owner, changes)
        else:
            send_votes(owner, batch)
    with links.store() as db:
        more = bool(changes or batch)
        delay = 3 if more else 30 if pending else 300
        db.execute("""UPDATE links SET due=?, retry=0, synced=?, refresh=? WHERE owner=?""",
                   (stamp + delay, None if more or pending else stamp, int(more), owner))


def tick(catalog_due):
    stamp = int(time.time())
    dirty = {links.recent_verdicts.popleft() for _ in range(len(links.recent_verdicts))}
    with links.store() as db:
        if dirty:
            db.execute("""UPDATE links SET due=0, synced=NULL
                WHERE phase='active' AND retry=0 AND owner IN (SELECT value FROM json_each(?))""",
                (json.dumps(sorted(dirty)),))
        db.execute("DELETE FROM grants WHERE expires<=?", (stamp,))
        link = db.execute("""SELECT owner, phase FROM links WHERE due<=?
            ORDER BY phase='removing' DESC, due, owner LIMIT 1""", (stamp,)).fetchone()
    # Withdrawals must still work while the catalog is unavailable.
    if stamp >= catalog_due and (not link or link["phase"] != "removing"):
        try:
            catalog_due = stamp + (2 if sync_catalog() else 60)
        except provider.Unavailable as exc:
            if exc.rate_limited:
                raise
            logging.getLogger(__name__).warning("solved.ac catalog unavailable")
            catalog_due = stamp + exc.retry_after
    if link:
        owner = link["owner"]
        with links.locked(owner):
            try:
                reconcile(owner)
            except provider.Unavailable as exc:
                with links.store() as db:
                    db.execute("UPDATE links SET retry=1, due=? WHERE owner=?", (stamp + exc.retry_after, owner))
                if exc.rate_limited:
                    raise
            except Exception:
                # Keep a malformed record from monopolizing the oldest-due slot.
                logging.getLogger(__name__).error("solved.ac account reconciliation failed")
                with links.store() as db:
                    db.execute("UPDATE links SET retry=1, due=? WHERE owner=?", (stamp + 120, owner))
    for operation in (catalog.read_feed, catalog.audit_catalog):
        try:
            operation()
        except provider.Unavailable as exc:
            if exc.rate_limited:
                raise
            logging.getLogger(__name__).warning("solved.ac %s unavailable", operation.__name__)
            return catalog_due, exc.retry_after
    return catalog_due, 1 if link else 2


async def dispatch(stop):
    catalog_due = 0
    while not stop.is_set() and provider.enabled():
        try:
            catalog_due, delay = await asyncio.to_thread(tick, catalog_due)
        except provider.Unavailable as exc:
            delay = exc.retry_after
        except Exception:
            # Never log a credential, callback body or provider response.
            logging.getLogger(__name__).error("solved.ac reconciliation failed")
            delay = 60
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
