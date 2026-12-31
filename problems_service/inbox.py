"""Durable board and submission alerts. Read state stays with the source event."""
from sqlite3 import Connection
import time
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from .config import settings
from .community_visibility import PUBLIC_COMMENTS
from .solved_ac import account_profile
from .db import get_db
from .inbox_protocol import InboxRequest
from .profile_stats import profile_stats

router = APIRouter()
RETENTION = 30 * 86400
VERDICTS = {"accepted": "정답", "wrong_answer": "오답", "compile_error": "컴파일 에러",
            "time_limit_exceeded": "시간 초과", "memory_limit_exceeded": "메모리 초과",
            "runtime_error": "런타임 에러", "output_limit_exceeded": "출력 초과", "system_error": "시스템 에러"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_events (
    id TEXT PRIMARY KEY NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    recipient TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s','now') AS INTEGER)),
    post_id TEXT REFERENCES community_posts(post_id) ON DELETE CASCADE,
    comment_id TEXT REFERENCES community_comments(comment_id) ON DELETE CASCADE,
    submission_id TEXT REFERENCES submissions(id) ON DELETE CASCADE,
    milestone INTEGER,
    event_key TEXT UNIQUE NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0,
    dismissed INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS inbox_recipient_time ON inbox_events(recipient,created_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS inbox_post ON inbox_events(post_id);
CREATE INDEX IF NOT EXISTS inbox_comment ON inbox_events(comment_id);
CREATE INDEX IF NOT EXISTS inbox_submission ON inbox_events(submission_id);
CREATE INDEX IF NOT EXISTS inbox_expiry ON inbox_events(created_at) WHERE milestone IS NULL;
CREATE TABLE IF NOT EXISTS inbox_moderation (
    event_id TEXT PRIMARY KEY REFERENCES inbox_events(id) ON DELETE CASCADE,
    subject TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS inbox_submission_final AFTER UPDATE OF status,score ON submissions
WHEN NEW.status IN ('accepted','wrong_answer','compile_error','runtime_error','time_limit_exceeded',
                   'memory_limit_exceeded','output_limit_exceeded','system_error')
 AND (OLD.status IS NOT NEW.status OR OLD.score IS NOT NEW.score)
BEGIN
    INSERT INTO inbox_events(recipient,kind,submission_id,event_key)
      VALUES (NEW.account_id,'submission',NEW.id,'submission:'||NEW.id)
    ON CONFLICT(event_key) DO UPDATE SET kind='rejudging',created_at=excluded.created_at,
        id=excluded.id,is_read=0,deleted=0,dismissed=0;
END;
"""


def comment_created(db, post, comment_id, actor, target):
    # One event per recipient, even when the post author is also the reply target.
    recipients = {post["author_account_id"]: "comment"}
    if target:
        recipients[target["author_account_id"]] = "reply"
    for recipient, kind in recipients.items():
        if recipient and recipient != actor:
            db.execute("""INSERT INTO inbox_events(recipient,kind,post_id,comment_id,event_key)
                        VALUES(?,?,?,?,?)""",
                       (recipient, kind, post["post_id"], comment_id, f"comment:{comment_id}:{recipient}"))


def like_added(db, row, actor):
    author = row["author_account_id"]
    if not author or author == actor:
        return
    post_id = row["post_id"]
    comment_id = row["comment_id"] if "comment_id" in row.keys() else None
    if comment_id:
        count = db.execute("SELECT COUNT(*) FROM community_comment_likes WHERE comment_id=? AND account_id<>?",
                           (comment_id, author)).fetchone()[0]
    else:
        count = db.execute("""SELECT COUNT(*) FROM community_post_marks
                              WHERE post_id=? AND kind='like' AND account_id<>?""", (post_id, author)).fetchone()[0]
    if count not in (5, 10, 25, 50) and (count < 100 or count % 100):
        return
    # Keep one high-water mark per target even after dismissal or a subsequent unlike.
    db.execute("""INSERT INTO inbox_events(recipient,kind,post_id,comment_id,event_key,milestone)
                  VALUES(?,'likes',?,?,?,?)
                  ON CONFLICT(event_key) DO UPDATE SET milestone=excluded.milestone,
                    created_at=excluded.created_at,id=excluded.id,is_read=0,deleted=0,dismissed=0
                  WHERE inbox_events.milestone < excluded.milestone""",
               (author, post_id, comment_id, f"likes:{post_id}:{comment_id or ''}", count))


def moderation_notice(db, entry, action, reason):
    # A notice belongs to the author even after the thread is hidden or removed.
    # Linking the event to the post/comment would filter it out or cascade-delete it.
    if "comment_id" in entry.keys():
        target = "reply" if entry["root_id"] else "comment"
        text = " ".join(entry["body"].split())
        subject = text[:80] + ("…" if len(text) > 80 else "")
    else:
        target, subject = "post", entry["title"]
    event = uuid4().hex
    db.execute("INSERT INTO inbox_events(id,recipient,kind,event_key) VALUES(?,?,?,?)",
               (event, entry["author_account_id"], target + "_" + action, "moderation:" + event))
    db.execute("INSERT INTO inbox_moderation(event_id,subject,reason) VALUES(?,?,?)", (event, subject, reason))


def project(row):
    kind = row["kind"]
    if row["reason"] is not None:
        target, action = kind.split("_")
        noun = {"post": "게시글을", "comment": "댓글을", "reply": "답글을"}[target]
        verb = {"hidden": "비공개로 전환했습니다", "deleted": "삭제했습니다"}[action]
        title = f"관리자가 내 {noun} {verb}"
        body = row["subject"]
        href = "/problems/community"
    elif row["submission_id"]:
        label = VERDICTS.get(row["status"], "채점 중")
        score = row["score"]
        if score is not None and row["status"] not in {"compile_error", "system_error"}:
            label = f"{score}점"
        title = ("재채점 결과" if kind == "rejudging" else "채점 결과") + f" ({label})"
        body = f'{row["problem_id"]:05d} {row["problem_title"]}'
        href = f'/problems/{row["problem_id"]}?view=mine'
    else:
        title = {"comment": "내 글에 새 댓글이 달렸습니다", "reply": "내 댓글에 답글이 달렸습니다"}.get(kind)
        if kind == "likes":
            subject = "댓글" if row["comment_id"] else "게시글"
            title = f'내 {subject}에 좋아요 {row["milestone"]:,}개가 모였습니다'
        body = row["title"]
        href = "/problems/community/" + quote(row["post_id"], safe="")
    return {"id": row["id"], "type": kind, "title": title, "body": body, "href": href,
            **({"reason": row["reason"]} if row["reason"] is not None else {}),
            "created_at": row["created_at"] * 1000, "read": bool(row["is_read"]),
            "dismissed": bool(row["dismissed"])}


VISIBLE = f""" FROM inbox_events AS e
 LEFT JOIN inbox_moderation AS m ON m.event_id=e.id
 LEFT JOIN community_posts AS p ON p.post_id=e.post_id
 LEFT JOIN {PUBLIC_COMMENTS} AS c ON c.comment_id=e.comment_id
 LEFT JOIN submissions AS s ON s.id=e.submission_id AND s.account_id=e.recipient
 LEFT JOIN publications AS q ON q.id=s.problem_id
 WHERE e.recipient=:recipient AND NOT e.deleted AND e.created_at>=:since
 AND (e.post_id IS NULL OR e.post_id NOT IN (SELECT post_id FROM board.hidden_posts))
 AND (e.comment_id IS NULL OR c.deleted=0)
 AND (e.submission_id IS NULL OR q.status='approved')"""


def practice_records(db, owner, limit, offset, *, by_tier=False):
    # Only the initial request needs the aggregate statistics.
    pages_only = offset > 0 or by_tier
    partner = None if pages_only else account_profile(owner).get("solved_ac")
    stats = profile_stats(db, owner, limit, offset, offset, problems_only=pages_only,
                          by_tier=by_tier, linked=partner is not None)
    if pages_only:
        return stats
    records = {key: stats[key] for key in ("problems", "unsolved_problems", "solved_count", "unsolved_count",
                                          "submission_count", "verdict_counts", "languages", "rank",
                                          "zoj_rank", "solved_ac_rank")}
    records["rating"] = {key: stats["rating"][key] for key in ("tier", "score", "base", "bonus", "top_problems")}
    if partner is not None:
        records["solved_ac"] = partner
    return records


@router.post("/services/inbox", include_in_schema=False)
def inbox(query: InboxRequest, request: Request, response: Response, db: Connection = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    if not query.authenticated("problems", settings.sso_client_secret, request.headers):
        raise HTTPException(401)
    records = query.action in {"records", "records-tier"}
    db.execute("BEGIN" if records or query.action in {"list", "stats"} else "BEGIN IMMEDIATE")
    if records:
        return practice_records(db, query.account_id, query.limit, query.offset, by_tier=query.action == "records-tier")
    if query.action == "stats":
        partner = account_profile(query.account_id)
        stats = profile_stats(db, query.account_id, 1, 0, 0, linked=bool(partner.get("solved_ac")))
        return {key: stats[key] for key in ("solved_count", "unsolved_count", "submission_count", "rank",
                "zoj_rank", "solved_ac_rank", "verdict_counts", "streak", "today", "activity")} | partner | {"rating": {k: stats["rating"][k] for k in
                ("score", "tier", "floor", "next_score", "next_tier", "history")}}
    db.execute("ATTACH DATABASE ? AS board", (str(settings.data_dir / "community.sqlite3"),))
    params = {"recipient": query.account_id, "since": int(time.time())-RETENTION,
              "limit": query.limit, "offset": query.offset, "id": query.notification_id, "at": query.issued_at}
    if query.action != "list":
        assignment = {"read": "is_read=1", "read-all": "is_read=1", "unread": "is_read=0",
                      "dismiss": "is_read=1,dismissed=1", "delete": "deleted=1"}[query.action]
        scope = "e.is_read=0 AND e.created_at<=:at" if query.action == "read-all" else "e.id=:id"
        count = db.execute(f"UPDATE inbox_events SET {assignment} WHERE id IN (SELECT e.id {VISIBLE} AND {scope})",
                           params).rowcount
        if not count and query.action != "read-all":
            raise HTTPException(404)
        return {"updated_count": count}
    total, unread = db.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE NOT e.is_read)" + VISIBLE, params).fetchone()
    rows = db.execute("SELECT e.*,m.subject,m.reason,p.title,s.status,s.score,s.problem_id,q.title AS problem_title" + VISIBLE +
                      " ORDER BY e.created_at DESC,e.id DESC LIMIT :limit OFFSET :offset", params)
    return {"items": [project(row) for row in rows], "total_count": total, "unread_count": unread}
