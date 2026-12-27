"""Public problem export, durable feed cursor and daily reconciliation."""
import json
import logging
import re
import time

from . import solved_ac as links, solved_provider as provider
from .config import settings
from .db import connect
from .submission_sharing import maximum_score

DAY = 86400


def revision(row):
    return links.digest(json.dumps([row[k] for k in ("current_revision_id", "digest", "title")]))


def title_language(language):
    return {"swedish": "sv", "icelandic": "is"}.get(language, language)


def problem(row):
    doc = json.loads(row["document"])
    original = title_language(doc.get("default_language") or "ko")
    titles = {title_language(lang): item["title"].strip() for lang, item in (doc.get("translations") or {}).items()
              if isinstance(item, dict) and isinstance(item.get("title"), str) and item["title"].strip()}
    titles[original] = row["title"]
    spec = json.loads(row["judge_spec"])
    total = maximum_score(spec) if spec.get("subtasks") else 1
    if not total:
        raise ValueError("Invalid scoring groups")
    return {"problemId": str(row["id"]), "number": row["id"], "fullScore": total,
            "hasSubtasks": bool(spec.get("subtasks")),
            "titles": [{"language": lang, "title": title, "isOriginal": lang == original}
                       for lang, title in sorted(titles.items())]}


def blocked(db, resource, owner=""):
    return {r[0] for r in db.execute("SELECT number FROM refusals WHERE resource=? AND owner=? AND retry_at>?",
                                    (resource, owner, int(time.time()))) if settings.allows_solved_problem(r[0])}


def acknowledged(db, resource, owner, number, result):
    error = result.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if result["status"] == "refused" and not (resource == "problems/remove" and code == "PROBLEM_NOT_FOUND"):
        if not isinstance(code, str) or not re.fullmatch("[A-Z_]{1,64}", code):
            code = "REFUSED"
        delay = 60 if code in ("PROBLEM_NOT_FOUND", "ACCOUNT_BEING_REMOVED") else DAY
        db.execute("INSERT OR REPLACE INTO refusals VALUES(?,?,?,?,?)",
                   (resource, owner, number, code, int(time.time()) + delay))
        if code == "PROBLEM_NOT_FOUND":
            db.execute("UPDATE catalog SET sent=0 WHERE number=?", (number,))
        logging.getLogger(__name__).warning("solved.ac %s problem %d refused (%s)", resource, number, code)
        return False
    db.execute("DELETE FROM refusals WHERE resource=? AND owner=? AND number=?", (resource, owner, number))
    return True


def mapping(db, number, record, *, feed=False):
    items = record.get("solvedacProblems")
    if not items:
        if feed:
            db.execute("DELETE FROM mapped_problems WHERE number=?", (number,))
        return
    if not isinstance(items, list) or not isinstance(items[0], dict):
        raise provider.Unavailable()
    first = items[0]
    remote = first.get("problemId")
    if type(remote) is not int or remote < 1:
        raise provider.Unavailable()
    if feed:
        level, tags = first.get("level"), first.get("tags")
        if (type(level) is not int or not 0 <= level <= 30 or not isinstance(tags, list)
                or not all(isinstance(tag, str) for tag in tags)):
            raise provider.Unavailable()
        db.execute("INSERT OR REPLACE INTO mapped_problems VALUES(?,?,?,?)",
                   (number, remote, level, json.dumps(tags)))
    else:
        db.execute("""INSERT INTO mapped_problems(number,remote_number) VALUES(?,?)
            ON CONFLICT(number) DO UPDATE SET remote_number=excluded.remote_number,level=NULL,tags=NULL
            WHERE excluded.remote_number!=remote_number""", (number, remote))


def sync_catalog(batch_size):
    if not settings.solved_problem_ids:
        return False
    # Narrow both sides of the diff. A smaller pilot must never unpublish other problems.
    stamp = int(time.time())
    with links.store() as db:
        old = {r["number"]: r for r in db.execute("SELECT number,revision,sent FROM catalog")
               if settings.allows_solved_problem(r["number"])}
        skip, keep = blocked(db, "problems"), blocked(db, "problems/remove")
    with connect() as db:
        db.execute("BEGIN")
        current = {r["id"]: revision(r) for r in db.execute("""
            SELECT id, current_revision_id, digest, title FROM publications WHERE status='approved' ORDER BY id""")
                   if settings.allows_solved_problem(r["id"])}
        removed = sorted(old.keys() - current.keys() - keep)
        changed = [n for n in current if n not in skip and
                   (n not in old or current[n] != old[n]["revision"] or not old[n]["sent"])]
        rows = db.execute("""SELECT id, title, document, judge_spec FROM publications
            WHERE status='approved' AND id IN (SELECT value FROM json_each(?)) ORDER BY id""",
            (json.dumps(changed[:batch_size]),))
        batch = [problem(r) for r in rows]
    for resource, items in (("problems/remove", [{"problemId": str(n)} for n in removed[:batch_size]]),
                            ("problems", batch)):
        if not items:
            continue
        results = provider.write(resource, items)
        with links.store() as db:
            for item, result in zip(items, results):
                n = int(item["problemId"])
                if not acknowledged(db, resource, "", n, result):
                    continue
                if resource == "problems/remove":
                    db.execute("DELETE FROM catalog WHERE number=?", (n,))
                    db.execute("DELETE FROM mapped_problems WHERE number=?", (n,))
                    db.execute("DELETE FROM pending WHERE number=?", (n,))
                    db.execute("DELETE FROM refusals WHERE number=?", (n,))
                else:
                    mapping(db, n, result)
                    db.execute("""INSERT INTO catalog(number,revision,full_score,sent,payload) VALUES(?,?,?,?,?)
                        ON CONFLICT(number) DO UPDATE SET revision=excluded.revision, payload=excluded.payload,
                            full_score=excluded.full_score, sent=excluded.sent""",
                               (n, current[n], item["fullScore"], stamp, json.dumps(item)))
    return max(len(changed), len(removed)) > batch_size


def read_feed():
    with links.store() as db:
        state = db.execute("SELECT * FROM feed").fetchone()
    stamp = int(time.time())
    after = state["cursor"]
    if after >= state["target"] and stamp - state["checked"] < 180:
        return
    result = provider.judge("changes", params={"after": after, "limit": 500})
    cursor, changes, more = result.get("cursor"), result.get("changes"), result.get("hasMore")
    if (type(cursor) is not int or cursor < after or type(more) is not bool
            or (more and cursor == after) or not isinstance(changes, list)):
        raise provider.Unavailable()
    with links.store() as db:
        for change in changes:
            if not isinstance(change, dict) or type(change.get("seq")) is not int or not after < change["seq"] <= cursor:
                raise provider.Unavailable()
            after = change["seq"]
            kind = change.get("type")
            item = change.get(kind)
            if not isinstance(item, dict):
                raise provider.Unavailable()
            if kind == "problem":
                key = item.get("problemId")
                if not isinstance(key, str) or type(item.get("removed")) is not bool:
                    raise provider.Unavailable()
                if not re.fullmatch("[1-9][0-9]{0,15}", key):
                    continue
                if item["removed"]:
                    db.execute("DELETE FROM mapped_problems WHERE number=?", (int(key),))
                else:
                    mapping(db, int(key), item, feed=True)
            elif kind == "account" and isinstance(item.get("accountId"), str) and "linkedUser" in item:
                # Feed can lag behind a relink. Reverify the live binding and immutable
                # OAuth id before trusting a handle or acting on an old unlink event.
                db.execute("""UPDATE links SET refresh=1, due=0 WHERE account_key=?
                              AND phase!='removing' AND retry=0""", (item["accountId"],))
            else:
                raise provider.Unavailable()
        db.execute("UPDATE feed SET cursor=?,checked=?", (cursor, 0 if more else stamp))


def audit_catalog():
    with links.store() as db:
        if time.time() - db.execute("SELECT audited FROM feed").fetchone()[0] < DAY:
            return
        known = {r[0]: json.loads(r[1]) for r in db.execute(
            "SELECT number,payload FROM catalog WHERE sent>0 AND payload IS NOT NULL") if settings.allows_solved_problem(r[0])}
    if not known:
        return
    # Never withdraw anything outside the catalog owned by this installation.
    missing = set(known)
    for remote in provider.pages("problems", "problems"):
        key = remote.get("problemId")
        if not isinstance(key, str) or not re.fullmatch("[1-9][0-9]{0,15}", key) or int(key) not in known:
            continue
        if remote.get("removed"):
            continue
        local = known[int(key)]
        if (all(local[k] == remote.get(k) for k in ("number", "fullScore", "hasSubtasks"))
                and sorted(remote.get("titles", []), key=lambda t: t["language"]) == local["titles"]):
            missing.discard(int(key))
    with links.store() as db:
        db.executemany("UPDATE catalog SET sent=0 WHERE number=?", [(n,) for n in missing])
        db.execute("UPDATE feed SET audited=?", (int(time.time()),))
