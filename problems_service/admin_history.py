"""Private, read-only projections plus an audited request to the existing sync worker."""

import json
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import admin_access, difficulty, difficulty_admin, publications, solved_ac as links, solved_provider
from .config import settings
from .db import now

router = APIRouter()


class Account(BaseModel):
    account_id: UUID


class Directory(BaseModel):
    accounts: list[Account] = Field(min_length=1, max_length=50)


def link_states(ids):
    if not solved_provider.enabled():
        return {owner: {"phase": "disabled"} for owner in ids}
    with links.store() as db:
        rows = db.execute("""
            SELECT owner,phase,consent,linked,checked,synced,retry,refresh,
                (SELECT count(*) FROM standings WHERE owner=l.owner AND sent>0) sent,
                (SELECT count(*) FROM contributions WHERE owner=l.owner) migrated,
                (SELECT count(*) FROM refusals WHERE owner=l.owner) refused
            FROM links l WHERE owner IN (SELECT value FROM json_each(?))""", (json.dumps(ids),)).fetchall()
    ratings = links.public_ratings(ids)
    result = {owner: {"phase": "local"} for owner in ids}
    scope = settings.solved_problem_ids
    for row in rows:
        owner = row["owner"]
        phase = row["phase"] if row["consent"] == links.CONSENT else "removing"
        result[owner] = {
            "phase": phase, "sync_scope": "all" if scope == "all" else "pilot" if scope else "off",
            "retrying": bool(row["retry"]), "queued": bool(row["refresh"]),
            **{k: row[k] for k in ("linked", "synced", "checked", "sent", "migrated", "refused")},
            **(ratings.get(owner, {}) if phase == "active" else {}),
        }
    return result


@router.post("/account-history")
def history(body: Directory, db: publications.Db):
    ids = [str(a.account_id) for a in body.accounts]
    args = (json.dumps(ids),)
    result = {owner: {"submissions": 0, "proposals": 0, "rated": None, "solved": state}
              for owner, state in link_states(ids).items()}
    for table, column, name in (("submissions", "account_id", "submissions"), ("publications", "author_id", "proposals")):
        for owner, count in db.execute(f"""SELECT {column}, COUNT(*) FROM {table}
                WHERE {column} IN (SELECT value FROM json_each(?)) GROUP BY {column}""", args):
            result[owner][name] = count
    if difficulty.path().is_file():
        with difficulty.store() as votes:
            counts = dict(votes.execute("""SELECT account_id, COUNT(*) FROM tier_votes
                WHERE state='rated' AND account_id IN (SELECT value FROM json_each(?)) GROUP BY account_id""", args))
            for owner in ids:
                result[owner]["rated"] = counts.get(owner, 0)
    return {"data": result}


class LogRequest(BaseModel):
    account: Account | None = None
    kind: Literal["operation", "execution", "all"] = "all"
    offset: int = Field(default=0, ge=0, le=1000000)
    limit: int = Field(default=25, ge=1, le=100)


@router.post("/activity")
def activity(body: LogRequest, db: publications.Db):
    owner = str(body.account.account_id) if body.account else None
    queries = []
    if body.kind != "operation":
        queries.append("""SELECT id,account_id actor,created_at at,'execution' kind,'submitted' action,
             '#'||problem_id||' · '||language||' · '||status context FROM submissions""")
    if body.kind != "execution":
        queries.extend([
            """SELECT post_id id,author_account_id actor,created_at at,'operation' kind,'post_created' action,
               category context FROM community_posts""",
            """SELECT comment_id id,author_account_id actor,created_at at,'operation' kind,'comment_created' action,
               '' context FROM community_comments""",
            """SELECT id,author_account_id actor,created_at at,'operation' kind,'workbook_created' action,
               visibility context FROM workbooks""",
            """SELECT id,author_id actor,created_at at,'operation' kind,'update_requested' action,
               '#'||problem_id||' · '||status context FROM problem_update_requests""",
            """SELECT id,reviewer_id actor,reviewed_at at,'operation' kind,'update_reviewed' action,
               '#'||problem_id||' · '||status context FROM problem_update_requests WHERE reviewed_at IS NOT NULL""",
            """SELECT id,author_id actor,requested_at at,'operation' kind,'publication_requested' action,
               '#'||id||' · '||status context FROM publications""",
            """SELECT id,reviewer_id actor,reviewed_at at,'operation' kind,'reviewed' action,
               '#'||id||' · '||status context FROM publications WHERE reviewed_at IS NOT NULL""",
            """SELECT id,actor,created_at at,'operation' kind,'revision_applied' action,
               '#'||problem_id context FROM problem_revision_audit""",
            """SELECT id,actor,created_at at,'operation' kind,'change_proposed' action,
               '#'||problem_id||' · '||status context FROM problem_change_proposals""",
            """SELECT id,actor,created_at at,'operation' kind,'rejudge_requested' action,
               '#'||problem_id||' · '||status context FROM rejudge_requests""",
        ])
        if solved_provider.enabled():
            # Page the combined timeline in SQL, including sync requests from the sidecar.
            path = (settings.data_dir / "solved-ac.sqlite3").resolve(strict=True)
            db.execute("PRAGMA query_only=ON")
            db.execute("ATTACH DATABASE ? AS partner", (str(path),))
            queries.append("""SELECT id,actor,created_at at,'operation' kind,'sync_requested' action,
                owner context FROM partner.admin_sync_requests""")
    where = "WHERE actor=:owner" if owner else ""
    params = {"owner": owner, "size": body.limit + 1, "start": body.offset}
    rows = db.execute(f"""SELECT * FROM ({" UNION ALL ".join(queries)}) {where}
        ORDER BY at DESC,action,id DESC LIMIT :size OFFSET :start""", params).fetchall()
    return {"data": {"more": len(rows) > body.limit, "items": [
        {"id": f"{r['action']}-{r['id']}", "actor": r["actor"], "occurred_at": r["at"],
         "action": r["action"], "kind": r["kind"], "context": r["context"]} for r in rows[:body.limit]
    ]}}


ReadVotes = Annotated[admin_access.AdminActor, Depends(admin_access.require("users.view", "problems.content.view"))]
Resync = Annotated[admin_access.AdminActor, Depends(admin_access.require("users.view", "users.update", "problems.content.update"))]


@router.get("/accounts/{account_id}/contributions")
def contributions(account_id: UUID, db: publications.Db, actor: ReadVotes,
                  offset: Annotated[int, Query(ge=0, le=1000000)] = 0):
    owner = str(account_id)
    with difficulty_admin.report_db(db) as votes:
        rows = votes.execute("""SELECT v.problem_id,p.title,v.version,v.target,v.state,v.submitted_at
           FROM tier_votes v JOIN catalog.publications p ON p.id=v.problem_id
           WHERE v.account_id=? AND p.status='approved'
           ORDER BY v.submitted_at DESC,v.problem_id LIMIT 26 OFFSET ?""", (owner, offset)).fetchall()
    records = {}
    if solved_provider.enabled():
        with links.store() as partner:
            for row in partner.execute("""SELECT n.value,c.version,r.code,s.sent,s.score,p.full_score
                 FROM json_each(?) n JOIN links l ON l.owner=? AND l.phase='active' AND l.consent=?
                 LEFT JOIN contributions c ON c.owner=l.owner AND c.number=n.value
                 LEFT JOIN refusals r ON r.resource='contributions' AND r.owner=l.owner AND r.number=n.value
                 LEFT JOIN standings s ON s.owner=l.owner AND s.number=n.value
                 LEFT JOIN catalog p ON p.number=n.value AND p.sent>0""",
                 (json.dumps([r["problem_id"] for r in rows]), owner, links.CONSENT)):
                records[row[0]] = row
    items = []
    for vote in rows[:25]:
        number = vote["problem_id"]
        record = records.get(number)
        state = "local"
        if vote["state"] == "rated" and record:
            if record["version"] == vote["version"]:
                state = "sent"
            elif vote["target"] > 30 or not settings.allows_solved_problem(number):
                state = "excluded"
            elif record["code"]:
                state = "refused"
            elif not record["sent"] or record["score"] != record["full_score"]:
                state = "awaiting_result"
            else:
                state = "pending"
        items.append({"number": number, "title": vote["title"], "state": vote["state"],
                      "grade": difficulty.grade(vote["target"]), "submitted_at": vote["submitted_at"],
                      "transfer": state, "error": record["code"] if state == "refused" else None})
    return {"data": {"items": items, "more": len(rows) > 25}}


@router.post("/accounts/{account_id}/resync")
def resync(account_id: UUID, actor: Resync):
    links.require_ready()
    owner = str(account_id)
    with links.locked(owner), links.store() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM links WHERE owner=? AND phase='active' AND consent=?",
                          (owner, links.CONSENT)).fetchone():
            raise HTTPException(409, "현재 동의가 유효한 연동 계정만 동기화할 수 있습니다.")
        if db.execute("SELECT 1 FROM admin_sync_requests WHERE owner=? AND stamp>?",
                      (owner, int(time.time()) - 60)).fetchone():
            raise HTTPException(429, "잠시 후 다시 시도해 주세요.")
        db.execute("INSERT INTO admin_sync_requests(actor,owner,created_at,stamp) VALUES(?,?,?,?)",
                   (actor.account_id, owner, now(), int(time.time())))
        # Keep provider backoff, the export allowlist and prior acknowledgements intact.
        db.execute("UPDATE links SET refresh=1,due=CASE WHEN retry=0 THEN 0 ELSE due END WHERE owner=?", (owner,))
        db.execute("UPDATE refusals SET retry_at=0 WHERE resource='contributions' AND owner=?", (owner,))
    return {"data": {"queued": True}}
