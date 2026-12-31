"""Opt-in solved.ac linking. The ZOJ session and local rating remain independent."""
from collections import deque
from contextlib import closing, contextmanager
import fcntl
import hashlib
import hmac
import re
import json
import secrets
import sqlite3
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StrictBool

from . import solved_provider as provider, sso
from .auth import ProblemsUser, require_problems_user
from .config import settings

router = APIRouter(prefix="/solved-ac", tags=["solved.ac"])
Viewer = Annotated[ProblemsUser, Depends(require_problems_user)]
CONSENT = 2
FRESH = 24 * 3600
# Both dispatchers share the single worker. Hints are best-effort. A missed
# hint (restart, overflow) is recovered by periodic database reconciliation.
recent_verdicts = deque(maxlen=2048)


def judged(owner):
    if provider.enabled():
        recent_verdicts.append(owner)


@contextmanager
def store():
    with closing(sqlite3.connect((settings.data_dir / "solved-ac.sqlite3").resolve().as_uri() + "?mode=rw",
                                 uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            yield db


def initialize():
    (settings.data_dir / "solved-ac.sqlite3").touch(mode=0o600, exist_ok=True)
    with store() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS sso_receipts (proof TEXT PRIMARY KEY, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS identities (
            owner TEXT PRIMARY KEY, account_key TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS pending_image_offers (owner TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS grants (
            owner TEXT PRIMARY KEY, state TEXT NOT NULL, proof TEXT NOT NULL, expires INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS links (
            owner TEXT PRIMARY KEY, account_key TEXT NOT NULL UNIQUE, remote_id INTEGER UNIQUE,
            phase TEXT NOT NULL CHECK (phase IN ('checking','active','removing')),
            consent INTEGER NOT NULL, linked INTEGER NOT NULL,
            handle TEXT, tier TEXT, score INTEGER, checked INTEGER, synced INTEGER,
            retry INTEGER NOT NULL DEFAULT 0, due INTEGER NOT NULL DEFAULT 0,
            refresh INTEGER NOT NULL DEFAULT 0, audited INTEGER NOT NULL DEFAULT 0,
            profile_stats TEXT
        );
        CREATE TABLE IF NOT EXISTS feed (
            id INTEGER PRIMARY KEY CHECK(id=1), cursor INTEGER NOT NULL DEFAULT 0,
            target INTEGER NOT NULL DEFAULT 0, checked INTEGER NOT NULL DEFAULT 0,
            audited INTEGER NOT NULL DEFAULT 0
        );
        INSERT OR IGNORE INTO feed(id) VALUES(1);
        CREATE TABLE IF NOT EXISTS mapped_problems (
            number INTEGER PRIMARY KEY, remote_number INTEGER NOT NULL,
            level INTEGER, tags TEXT
        );
        CREATE TABLE IF NOT EXISTS refusals (
            resource TEXT NOT NULL, owner TEXT NOT NULL, number INTEGER NOT NULL,
            code TEXT NOT NULL, retry_at INTEGER NOT NULL, PRIMARY KEY(resource,owner,number)
        );
        CREATE TABLE IF NOT EXISTS pending (
            owner TEXT REFERENCES links(owner) ON DELETE CASCADE, number INTEGER,
            payload TEXT NOT NULL, PRIMARY KEY(owner,number)
        );
        CREATE TABLE IF NOT EXISTS contributions (
            owner TEXT REFERENCES links(owner) ON DELETE CASCADE, number INTEGER,
            version INTEGER NOT NULL, PRIMARY KEY(owner,number)
        );
        CREATE TABLE IF NOT EXISTS contribution_checks (
            owner TEXT PRIMARY KEY REFERENCES links(owner) ON DELETE CASCADE,
            page INTEGER NOT NULL, due INTEGER NOT NULL, audited INTEGER NOT NULL DEFAULT 0,
            total INTEGER, confirmed TEXT NOT NULL DEFAULT '[]', found TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS contribution_due ON contribution_checks(due) WHERE page>0;
        CREATE TABLE IF NOT EXISTS admin_sync_requests (
            id INTEGER PRIMARY KEY, actor TEXT NOT NULL, owner TEXT NOT NULL, created_at TEXT NOT NULL, stamp INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS sync_requests_owner ON admin_sync_requests(owner,stamp);
        CREATE INDEX IF NOT EXISTS links_due ON links(due);
        CREATE TABLE IF NOT EXISTS catalog (
            number INTEGER PRIMARY KEY, revision TEXT NOT NULL, full_score REAL NOT NULL, sent INTEGER NOT NULL, payload TEXT
        );
        CREATE TABLE IF NOT EXISTS standings (
            owner TEXT REFERENCES links(owner) ON DELETE CASCADE,
            number INTEGER REFERENCES catalog(number) ON DELETE CASCADE,
            score REAL NOT NULL, sent INTEGER NOT NULL, payload TEXT, PRIMARY KEY(owner, number)
        );
        """)
        # A development database may have been created by the pre-partner prototype.
        if "payload" not in {row[1] for row in db.execute("PRAGMA table_info(standings)")}:
            db.execute("ALTER TABLE standings ADD COLUMN payload TEXT")
        if "payload" not in {row[1] for row in db.execute("PRAGMA table_info(catalog)")}:
            db.execute("ALTER TABLE catalog ADD COLUMN payload TEXT")
            db.execute("UPDATE catalog SET sent=0")
        if "audited" not in {row[1] for row in db.execute("PRAGMA table_info(links)")}:
            db.execute("ALTER TABLE links ADD COLUMN audited INTEGER NOT NULL DEFAULT 0")
        if "schools" not in {row[1] for row in db.execute("PRAGMA table_info(links)")}:
            db.execute("ALTER TABLE links ADD COLUMN schools TEXT")
            db.execute("UPDATE links SET refresh=1,due=0 WHERE phase='active' AND retry=0")
        if "affiliation_sync" not in {row[1] for row in db.execute("PRAGMA table_info(links)")}:
            db.execute("ALTER TABLE links ADD COLUMN affiliation_sync INTEGER NOT NULL DEFAULT 1")
        if "affiliation_types" not in {row[1] for row in db.execute("PRAGMA table_info(links)")}:
            db.execute("ALTER TABLE links ADD COLUMN affiliation_types TEXT")
            db.execute("UPDATE links SET refresh=1,due=0 WHERE phase='active' AND retry=0 AND affiliation_sync=1")
        db.execute("INSERT OR IGNORE INTO identities SELECT owner,account_key FROM links")
        if "display_name" not in {row[1] for row in db.execute("PRAGMA table_info(links)")}:
            db.execute("ALTER TABLE links ADD COLUMN display_name TEXT")
            db.execute("UPDATE links SET refresh=1,due=0 WHERE phase='active' AND retry=0")
        if "profile_stats" not in {row[1] for row in db.execute("PRAGMA table_info(links)")}:
            db.execute("ALTER TABLE links ADD COLUMN profile_stats TEXT")
            db.execute("UPDATE links SET refresh=1 WHERE phase='active'")
            db.execute("UPDATE links SET due=0 WHERE phase='active' AND retry=0")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def locked(owner):
    # Serialize link, unlink and a single outbound batch across the API and
    # dispatcher. Never keep a database write transaction open over the network.
    path = settings.data_dir / (".solved-" + digest(owner)[:2] + ".lock")
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _profiles(owners):
    if not provider.enabled() or not owners:
        return None
    try:
        with store() as db:
            rows = db.execute("""
                SELECT owner, phase, handle, tier, score, checked, affiliation_sync, schools, affiliation_types,
                       profile_stats,
                       (phase='active' AND checked>=? AND consent=?) AS visible
                FROM links WHERE owner IN (SELECT value FROM json_each(?))
            """, (int(time.time()) - FRESH, CONSENT, json.dumps(owners)))
            return {r["owner"]: r for r in rows}
    except sqlite3.Error:
        # A failed lookup must not be presented as a disconnected account.
        return None


def _affiliations(row):
    if not row["affiliation_sync"]:
        return []
    # Prior to company support, every name cached in schools was a school.
    names = json.loads(row["schools"] or "{}")
    kinds = json.loads(row["affiliation_types"] or "{}")
    return [{"id": key, "name": name, "kind": kinds.get(key, "school")}
            for key, name in sorted(names.items(), key=lambda pair: (pair[1], pair[0]))]


def _rating(row):
    return {k: row[k] for k in ("handle", "tier", "score", "checked")} | {"affiliations": _affiliations(row)}


def public_ratings(owners):
    return {owner: _rating(row) for owner, row in (_profiles(owners) or {}).items() if row["visible"]}


def ranking_profiles():
    if not provider.enabled():
        return {}
    with store() as db:
        return {row["owner"]: {"tier": row["tier"], "score": row["score"],
                               "affiliations": _affiliations(row)}
                for row in db.execute("""SELECT owner,tier,score,affiliation_sync,schools,affiliation_types FROM links
                    WHERE phase='active' AND checked>=? AND consent=? AND tier IS NOT NULL AND score IS NOT NULL""",
                                      (int(time.time()) - FRESH, CONSENT))}


def account_profile(owner):
    """Include link state and cached statistics only for the signed-in owner."""
    rows = _profiles([owner])
    if rows is None:
        return {}
    row = rows.get(owner)
    if row is None:
        return {"solved_phase": "local"}
    if row["visible"]:
        stats = json.loads(row["profile_stats"] or "{}")
        details = {key: stats.get(key) for key in ("class_level", "solved_count", "streak")}
        return {"solved_phase": "active", "solved_ac": _rating(row) | details}
    return {"solved_phase": "checking" if row["phase"] == "active" else row["phase"]}


def public_profile(owner):
    rating = public_ratings([owner]).get(owner)
    return {"solved_ac": rating} if rating else {}


def require_ready():
    if not provider.enabled():
        raise HTTPException(503, "solved.ac 연동을 아직 사용할 수 없습니다.")


def status(owner):
    with store() as db:
        row = db.execute("""SELECT phase, synced, retry, affiliation_sync, schools, affiliation_types,
            (SELECT count(*) FROM standings WHERE owner=links.owner AND sent>0) AS sent,
            (SELECT count(*) FROM contributions WHERE owner=links.owner) AS migrated,
            (SELECT count(*) FROM refusals WHERE owner=links.owner) AS refused FROM links WHERE owner=?""",
            (owner,)).fetchone()
    if not row:
        return {"phase": "local"}
    scope = settings.solved_problem_ids
    return {"phase": row["phase"], "synced": row["synced"], "sent": row["sent"],
            "affiliation_sync": bool(row["affiliation_sync"]),
            "affiliations": _affiliations(row),
            "sync_scope": "all" if scope == "all" else "pilot" if scope else "off",
            "migrated": row["migrated"], "refused": row["refused"],
            "retrying": bool(row["retry"]), **public_profile(owner)}


@router.get("")
def summary(viewer: Viewer):
    if not provider.enabled():
        return {"phase": "disabled"}
    # Only the authenticated settings view revalidates. Public views stay local.
    owner = viewer.account_id
    with locked(owner):
        with store() as db:
            row = db.execute("""SELECT account_key, remote_id FROM links
                                WHERE owner=? AND phase='active' AND consent=?""", (owner, CONSENT)).fetchone()
        if row:
            try:
                profile = provider.verified(row["account_key"], row["remote_id"])
            except provider.Unavailable:
                raise HTTPException(503, "solved.ac 연동 상태를 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.") from None
            if profile is None:
                forget(owner)
            else:
                save_profile(owner, profile)
        return status(owner)


class Consent(BaseModel):
    accepted: StrictBool
    version: int = Field(strict=True)


class Callback(BaseModel):
    state: str = Field(pattern=r"^[a-zA-Z0-9_-]{43}$")
    verifier: str = Field(pattern=r"^[a-zA-Z0-9_-]{86}$")
    code: str = Field(min_length=1, max_length=4096)


@router.post("/start")
def start(body: Consent, viewer: Viewer):
    require_ready()
    if not body.accepted or body.version != CONSENT:
        raise HTTPException(400, "연동 범위를 확인하고 동의해 주세요.")
    owner = viewer.account_id
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    stamp = int(time.time())
    with locked(owner), store() as db:
        if db.execute("SELECT 1 FROM links WHERE owner=?", (owner,)).fetchone():
            raise HTTPException(409, "기존 연동 상태를 먼저 확인해 주세요.")
        db.execute("DELETE FROM grants WHERE expires<=?", (stamp,))
        db.execute("INSERT OR REPLACE INTO grants VALUES(?,?,?,?)",
                   (owner, digest(state), digest(verifier), stamp + 600))
    return {"url": provider.authorize(state, verifier), "verifier": verifier}


def save_profile(owner, profile, *, enable_affiliations=False):
    with store() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT affiliation_sync FROM links WHERE owner=? AND remote_id=? AND phase!='removing'",
                         (owner, profile.id)).fetchone()
        if not row:
            return
        sync = enable_affiliations or bool(row["affiliation_sync"])
        names, kinds = profile.public_affiliations() if sync else (None, None)
        db.execute("""UPDATE links SET phase='active', handle=?, tier=?, score=?, affiliation_sync=?,
                      schools=?, affiliation_types=?, profile_stats=?, checked=?, retry=0 WHERE owner=? AND remote_id=?""",
                   (profile.handle, profile.label(), profile.rating, sync,
                    json.dumps(names) if names else None, json.dumps(kinds) if kinds else None,
                    json.dumps(profile.public_stats()), int(time.time()), owner, profile.id))


def set_affiliation_sync(owner, enabled):
    if not isinstance(enabled, bool):
        raise HTTPException(422, "소속 정보 설정을 확인해 주세요.")
    with locked(owner):
        with store() as db:
            row = db.execute("""SELECT account_key, remote_id FROM links
                                WHERE owner=? AND phase='active' AND consent=?""", (owner, CONSENT)).fetchone()
            if not row:
                raise HTTPException(409, "solved.ac 연동 상태를 확인해 주세요.")
            if not enabled:
                db.execute("UPDATE links SET affiliation_sync=0, schools=NULL, affiliation_types=NULL WHERE owner=?", (owner,))
        if enabled:
            profile = provider.verified(row["account_key"], row["remote_id"])
            if not profile:
                forget(owner)
                return status(owner)
            save_profile(owner, profile, enable_affiliations=True)
        return status(owner)


@router.post("/complete")
def complete(body: Callback, viewer: Viewer):
    return complete_for(body, viewer.account_id, zoj_handle=viewer.handle)


def complete_for(body: Callback, owner: str, expected_id=None, *, zoj_handle=None):
    require_ready()
    with locked(owner):
        with store() as db:
            grant = db.execute("""DELETE FROM grants WHERE owner=? AND state=? AND proof=?
                                  AND expires>?""",
                               (owner, digest(body.state), digest(body.verifier), int(time.time())))
            if grant.rowcount != 1:
                raise HTTPException(400, "연동 요청이 만료되었거나 계정이 다릅니다. 다시 시작해 주세요.")
        try:
            with provider.exchange(body.code, body.verifier) as (user, token):
                if expected_id is not None and user.id != expected_id:
                    raise HTTPException(409, "가입을 시작한 solved.ac 계정과 다릅니다. 같은 계정으로 승인해 주세요.")
                return bind(owner, user, token, zoj_handle)
        except provider.Unavailable:
            raise HTTPException(502, "solved.ac 승인을 확인할 수 없습니다. 다시 시작해 주세요.") from None


CONFLICTS = {
    "ACCOUNT_LINKED_ELSEWHERE": "이 ZOJ 계정에 연결된 다른 solved.ac 계정에서 먼저 연동을 해제해 주세요.",
    "USER_HAS_ACCOUNT": "이 solved.ac 계정은 다른 ZOJ 계정과 연결돼 있습니다. 기존 연동을 먼저 해제해 주세요.",
    "ACCOUNT_BEING_REMOVED": "계정을 삭제하는 중입니다. 삭제가 끝난 뒤 다시 시도해 주세요.",
}


def public_handle(value):
    # Only trust the handle from the authenticated session or the signed SSO bridge.
    if isinstance(value, str) and re.fullmatch(r"[a-z0-9_.]{4,16}|[a-z0-9][a-z0-9_]{2,23}", value):
        if value.strip("."):
            return value
    return None


def current_handle(owner):
    profile = sso.public_profiles([owner]).get(owner)
    return public_handle(profile.get("handle")) if isinstance(profile, dict) else None


def bind(owner, user, token, zoj_handle):
    with store() as db:
        if db.execute("SELECT 1 FROM links WHERE owner=? OR remote_id=?", (owner, user.id)).fetchone():
            raise HTTPException(409, CONFLICTS["USER_HAS_ACCOUNT"])
        identity = db.execute("SELECT account_key FROM identities WHERE owner=?", (owner,)).fetchone()
    key = identity[0] if identity else None
    # A disconnected legacy key can retire only on a new OAuth approval. Never
    # detach an existing account or move its standings to a different owner.
    if key and re.fullmatch("[0-9a-f]{32}", key) and provider.linked_user(key) is None:
        key = None
    if not key:
        key = public_handle(zoj_handle) or current_handle(owner)
        if not key:
            raise HTTPException(503, "ZOJ 아이디를 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.")
    with store() as db:
        db.execute("BEGIN IMMEDIATE")
        # A renamed ZOJ handle can be reused. Never give its old partner history
        # to a different owner. The suffix is outside the ZOJ handle alphabet.
        if db.execute("SELECT 1 FROM identities WHERE account_key=? COLLATE NOCASE AND owner!=?",
                      (key, owner)).fetchone():
            key += "-" + secrets.token_hex(4)
        db.execute("""INSERT INTO identities(owner,account_key) VALUES(?,?)
                      ON CONFLICT(owner) DO UPDATE SET account_key=excluded.account_key""", (owner, key))
        # Identities survive unlinking. Only new users get the first-link prompt,
        # and a failed approval must not consume it.
        if identity is None:
            db.execute("INSERT OR IGNORE INTO pending_image_offers(owner) VALUES(?)", (owner,))
        inserted = db.execute("""INSERT OR IGNORE INTO links
            (owner, account_key, remote_id, phase, consent, linked)
            VALUES(?,?,?,'checking',?,?)""", (owner, key, user.id, CONSENT, int(time.time())))
        if not inserted.rowcount:
            raise HTTPException(409, CONFLICTS["USER_HAS_ACCOUNT"])
    try:
        provider.attach(key, token)
    except provider.Unavailable as exc:
        if exc.code in CONFLICTS:
            forget(owner)
            raise HTTPException(409, CONFLICTS[exc.code]) from None
        # A timeout may follow a successful POST. Check with public reads before writing.
        if exc.code != "UNAVAILABLE" or exc.rate_limited:
            forget(owner)
            raise
        return status(owner)
    # Acknowledged link: preserve the reservation on a transient profile read failure.
    try:
        profile = provider.verified(key, user.id)
        if profile:
            save_profile(owner, profile)
    except provider.Unavailable as exc:
        with store() as db:
            db.execute("UPDATE links SET due=?,retry=1 WHERE owner=?", (int(time.time()) + exc.retry_after, owner))
    return status(owner)


def forget(owner):
    with store() as db:
        db.execute("DELETE FROM links WHERE owner=?", (owner,))
        db.execute("DELETE FROM refusals WHERE owner=?", (owner,))


def contribution_destination(owner, number, *, check=False):
    if not provider.enabled() or not settings.allows_solved_problem(number):
        return None
    with store() as db:
        row = db.execute("""SELECT m.remote_number,l.checked FROM links l
            LEFT JOIN mapped_problems m ON m.number=?
            WHERE l.owner=? AND l.phase='active' AND l.consent=?""", (number, owner, CONSENT)).fetchone()
        if row is None:
            return {"linked": False, "problem_id": None}
        destination = {"linked": True, "problem_id": row["remote_number"]}
        if check and row["remote_number"] and (row["checked"] or 0) >= time.time() - FRESH:
            from . import solved_contributions
            destination.update(solved_contributions.status(db, owner, row["remote_number"]))
        return destination


def withdraw(owner):
    with store() as db:
        db.execute("DELETE FROM grants WHERE owner=?", (owner,))
        for table in ("standings", "pending", "contributions", "contribution_checks", "refusals"):
            db.execute(f"DELETE FROM {table} WHERE owner=?", (owner,))
        db.execute("""UPDATE links SET phase='removing', handle=NULL, schools=NULL, affiliation_types=NULL, tier=NULL, score=NULL,
                      profile_stats=NULL, checked=NULL, synced=NULL, remote_id=NULL, due=0, retry=0 WHERE owner=?""", (owner,))


@router.delete("")
def unlink(viewer: Viewer):
    require_ready()
    with locked(viewer.account_id):
        withdraw(viewer.account_id)
        return status(viewer.account_id)


@router.post("/webhook", status_code=204)
async def webhook(request: Request):
    secret = settings.solved_webhook_secret
    if not provider.enabled() or not secret:
        raise HTTPException(404)
    signature = re.fullmatch(r"t=([0-9]{1,12}),v1=([0-9a-f]{64})",
                             request.headers.get("Solvedac-Signature", ""))
    if not signature or abs(time.time() - int(signature[1])) > 300:
        raise HTTPException(401)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 4096:
            raise HTTPException(413)
        raw.extend(chunk)
    expected = hmac.new(secret.get_secret_value().encode(), signature[1].encode() + b"." + raw,
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature[2], expected):
        raise HTTPException(401)
    try:
        body = json.loads(raw)
    except ValueError:
        raise HTTPException(400) from None
    if (not isinstance(body, dict) or body.get("ojId") != settings.solved_judge_id
            or body.get("type") not in ("test", "changes") or type(body.get("cursor")) is not int
            or not 0 <= body["cursor"] <= 2**53-1 or not isinstance(body.get("sentAt"), str)):
        raise HTTPException(400)
    if body["type"] == "changes":
        # A monotonic watermark also deduplicates retries across API workers.
        from starlette.concurrency import run_in_threadpool
        await run_in_threadpool(notify, body["cursor"])
    return Response(status_code=204)


def notify(cursor):
    with store() as db:
        db.execute("UPDATE feed SET target=max(target,?)", (cursor,))


def login_owner(remote_id):
    """A cached handle, a pending link or a revoked judge association cannot sign in."""
    with store() as db:
        row = db.execute("SELECT owner,account_key,phase,consent FROM links WHERE remote_id=?", (remote_id,)).fetchone()
    if not row:
        return None
    if row["phase"] != "active" or row["consent"] != CONSENT:
        raise HTTPException(409, "연동 확인 중입니다. 기존 ZOJ 로그인 수단을 이용해 주세요.")
    with locked(row["owner"]):
        with store() as db:
            if not db.execute("SELECT 1 FROM links WHERE owner=? AND remote_id=? AND phase='active' AND consent=?",
                              (row["owner"], remote_id, CONSENT)).fetchone():
                raise HTTPException(409, "연동 상태가 변경되었습니다. 다시 로그인해 주세요.")
        if not provider.verified(row["account_key"], remote_id):
            raise HTTPException(409, "연동을 확인할 수 없습니다. 기존 ZOJ 로그인 수단을 이용해 주세요.")
        return row["owner"]


def sso_link_status(owner, result):
    # Only the SSO linking screen consumes the offer, including delayed approval.
    if result["phase"] == "active":
        with store() as db:
            if db.execute("DELETE FROM pending_image_offers WHERE owner=?", (owner,)).rowcount:
                return {**result, "offer_images": True}
    return result


def profile_image_sources(owner, kind):
    """Resolve only the signed-in owner's current link. Never expose URLs in public stats."""
    if kind not in ("avatar", "banner"):
        raise HTTPException(400, "이미지 종류를 확인해 주세요.")
    with locked(owner):
        with store() as db:
            row = db.execute("""SELECT account_key, remote_id FROM links
                                WHERE owner=? AND phase='active' AND consent=?""", (owner, CONSENT)).fetchone()
        profile = row and provider.verified(row["account_key"], row["remote_id"])
        if not profile:
            raise HTTPException(409, "solved.ac 계정 연동을 먼저 확인해 주세요.")
        background = profile.background or {}
        urls = [profile.profile_image_url] if kind == "avatar" else [
            background.get("backgroundImageUrl"), background.get("fallbackBackgroundImageUrl")]
        return {"urls": [url for url in urls if isinstance(url, str) and 0 < len(url) <= 2048]}


def sso_operation(action, owner, data):
    require_ready()
    try:
        if action == "contest-qualifications":
            # Read the same consent- and freshness-filtered snapshot as public profiles.
            ids = data["accounts"]
            if not isinstance(ids, list) or len(ids) > 100 or not all(isinstance(k, str) for k in ids):
                raise ValueError()
            rows = _profiles(ids)
            if rows is None:
                raise HTTPException(503, "solved.ac 통계를 조회할 수 없습니다.")
            return {k: {"handle": row["handle"], "checked": row["checked"],
                        "solved_count": json.loads(row["profile_stats"] or "{}").get("solved_count"),
                        "affiliations": [item["name"] for item in _affiliations(row)]}
                    for k, row in rows.items() if row["visible"]}
        if action == "login-start":
            return {"url": provider.authorize(data["state"], data["verifier"], scope="profile")}
        if action == "login":
            proof = Callback.model_validate(data)
            with provider.exchange(proof.code, proof.verifier, scope="profile") as (user, _):
                return {"owner": login_owner(user.id), "id": user.id, "handle": user.handle}
        if action == "recheck":
            return {"owner": login_owner(data["id"])}
        if not owner:
            raise HTTPException(401)
        viewer = ProblemsUser(account_id=owner)
        if action == "status":
            return sso_link_status(owner, summary(viewer))
        if action == "profile-image":
            return profile_image_sources(owner, data["kind"])
        if action == "affiliation-sync":
            return set_affiliation_sync(owner, data["enabled"])
        if action == "unlink":
            return unlink(viewer)
        if action == "start":
            return start(Consent.model_validate(data), viewer)
        if action == "complete":
            result = complete_for(Callback.model_validate(data), owner, data.get("expected_id"),
                                  zoj_handle=data.get("zoj_handle"))
            return sso_link_status(owner, result)
    except provider.Unavailable:
        raise HTTPException(502, "solved.ac 인증을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.") from None
    except (KeyError, ValueError, TypeError):
        raise HTTPException(400, "연동 요청을 확인해 주세요.") from None
    raise HTTPException(400)


@router.post("/sso", include_in_schema=False)
async def sso_bridge(request: Request):
    """The shared SSO is the only caller. No browser-supplied identity or forwarded cookies."""
    from starlette.concurrency import run_in_threadpool

    secret = settings.sso_client_secret
    stamp = request.headers.get("x-zoj-time", "")
    proof = request.headers.get("x-zoj-solved", "")
    if (not secret or len(secret.get_secret_value()) < 32 or not re.fullmatch("[0-9]{1,12}", stamp)
            or abs(time.time() - int(stamp)) > 60 or not re.fullmatch("[0-9a-f]{64}", proof)):
        raise HTTPException(401)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 32768:
            raise HTTPException(413)
        body.extend(chunk)
    mac = hmac.new(secret.get_secret_value().encode(), b"zoj-solved-v1\n" + stamp.encode() + b"\n" + body,
                   hashlib.sha256).hexdigest()
    if not hmac.compare_digest(mac, proof):
        raise HTTPException(401)
    query = json.loads(body)
    require_ready()
    with store() as db:
        db.execute("DELETE FROM sso_receipts WHERE expires < ?", (int(time.time()),))
        if not db.execute("INSERT OR IGNORE INTO sso_receipts VALUES(?, ?)", (proof, int(stamp) + 60)).rowcount:
            raise HTTPException(409, "이미 처리한 요청입니다.")
    return await run_in_threadpool(sso_operation, query["action"], query["owner"], query["data"])
