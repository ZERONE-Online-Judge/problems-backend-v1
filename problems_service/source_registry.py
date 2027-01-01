"""Immutable publication attribution. All writes share the caller's Problems transaction."""
import hashlib
import json
import re
from urllib.parse import quote, urlsplit
from uuid import UUID

from fastapi import HTTPException

from . import attribution, source_catalog, sso


SCHEMA = """
CREATE TABLE IF NOT EXISTS problem_sources (
    id INTEGER PRIMARY KEY,
    contest_id TEXT UNIQUE,
    title TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS problem_external_source ON problem_sources(title, url) WHERE contest_id IS NULL;
CREATE TABLE IF NOT EXISTS problem_attributions (
    id INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    source_id INTEGER REFERENCES problem_sources(id),
    label TEXT,
    sources TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS problem_credit_accounts (
    account_id TEXT PRIMARY KEY,
    last_handle TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS problem_credits (
    attribution_id INTEGER NOT NULL REFERENCES problem_attributions(id),
    position INTEGER NOT NULL,
    role TEXT NOT NULL,
    account_id TEXT REFERENCES problem_credit_accounts(account_id),
    external_name TEXT,
    CHECK ((account_id IS NULL) != (external_name IS NULL)),
    PRIMARY KEY(attribution_id, position),
    UNIQUE(attribution_id, role, account_id),
    UNIQUE(attribution_id, role, external_name)
);
""" + source_catalog.SCHEMA


def register(db, title, *, contest_id=None, url=None):
    if not title or not title.strip() or not title.isprintable() or len(title) > 200:
        raise HTTPException(422, "출처명을 확인해 주세요.")
    title = " ".join(title.split())
    if contest_id:
        contest_id = str(UUID(str(contest_id)))
        url = "https://contest.zoj.kr/contests/" + contest_id
    elif url:
        try:
            parsed = urlsplit(url)
            valid = (parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None
                     and parsed.port != 0
                     and len(url) <= 1000 and url.isprintable() and not re.search(r"[\s\\]", url))
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(422, "원문 주소를 확인해 주세요.")
    db.execute("INSERT INTO problem_sources(contest_id,title,url) VALUES(?,?,?) ON CONFLICT DO NOTHING",
               (contest_id, title, url or ""))
    if contest_id:
        row = db.execute("SELECT id,title FROM problem_sources WHERE contest_id=?", (contest_id,)).fetchone()
    else:
        row = db.execute("SELECT id,title FROM problem_sources WHERE contest_id IS NULL AND title=? AND url=?",
                         (title, url or "")).fetchone()
    source_catalog.ensure_edition(db, row[0], row[1])
    return row[0]


def reference(db, document):
    if not document.get("attribution_id"):
        return None
    row = db.execute("""SELECT s.* FROM problem_attributions a JOIN problem_sources s ON s.id=a.source_id
                        WHERE a.id=?""", (document["attribution_id"],)).fetchone()
    return dict(row) if row else None


def citation(ref):
    if not ref:
        return ""
    title = re.sub(r"([\\\[\]<>*_~\x60$|])", r"\\\1", ref["title"])
    if not ref["url"]:
        return title
    url = quote(ref["url"], safe=":/?&=%#@+-,;!~")
    return f"[{title}]({url})"


def resolve(handle):
    if not sso.enabled():
        return "local:" + handle.casefold(), handle
    try:
        account = sso.call("public-profiles/by-handle", {"handle": handle})
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        account = {}
    if (not account.get("account_id") or account.get("suspended")
            or (account.get("handle") or "").casefold() != handle.casefold()):
        raise HTTPException(422, f"ZOJ 회원 @{handle}을 확인해 주세요.")
    return account["account_id"], account["handle"]


def search(prefix):
    if not re.fullmatch(r"[a-z0-9_.]{2,24}", prefix):
        raise HTTPException(422, "핸들을 두 글자 이상 입력해 주세요.")
    response = sso.call("contributors/search", {"prefix": prefix})
    return {"handles": [handle for handle in response["handles"] if handle.startswith(prefix)][:8]}


def publication_accounts(author, contributors):
    """Resolve all selected accounts before opening the publication write transaction."""
    owner = author["handle"].casefold()
    identities = {owner: (author["account_id"], author["handle"])}
    handles = sorted({c["name"][1:] for c in contributors if c["name"].startswith("@")} - {owner})
    if handles:
        accounts = sso.call("contributors/resolve", {"handles": handles})["accounts"]
        for handle in handles:
            if not accounts.get(handle):
                raise HTTPException(422, f"ZOJ 회원 @{handle}을 확인해 주세요.")
            identities[handle] = accounts[handle], handle
    return identities


def save(db, document, info, source_id, *, identities=None):
    """Save one immutable set per distinct attribution, even across title-only edits."""
    identities = dict(identities or {})
    rows = []
    seen = set()
    for credit in info["credits"]:
        role, name = credit["kind"], credit["name"]
        account_id, external = None, name
        if name.startswith("@"):
            key = name[1:].casefold()
            if key not in identities:
                identities[key] = resolve(name[1:])
            account_id, handle = identities[key]
            external = None
            db.execute("""INSERT INTO problem_credit_accounts VALUES(?,?) ON CONFLICT(account_id)
                          DO UPDATE SET last_handle=excluded.last_handle WHERE last_handle!=excluded.last_handle""",
                       (account_id, handle))
        key = (role, account_id, external.casefold() if external else None)
        if key in seen:
            raise HTTPException(422, "같은 역할에 같은 기여자를 두 번 등록할 수 없습니다.")
        seen.add(key)
        rows.append((role, account_id, external))
    sources = json.dumps(info["sources"], ensure_ascii=False, sort_keys=True)
    fingerprint = hashlib.sha256(json.dumps([source_id, info["label"], sources, rows]).encode()).hexdigest()
    identifier = db.execute("SELECT id FROM problem_attributions WHERE fingerprint=?", (fingerprint,)).fetchone()
    if identifier:
        value = identifier[0]
    else:
        value = db.execute("""INSERT INTO problem_attributions(fingerprint,source_id,label,sources)
                              VALUES(?,?,?,?)""", (fingerprint, source_id, info["label"], sources)).lastrowid
        db.executemany("INSERT INTO problem_credits VALUES(?,?,?,?,?)",
                       [(value, index, *row) for index, row in enumerate(rows)])
    document.pop("attribution", None)
    document["attribution_id"] = value


def load(db, document, *, identities=None):
    """Resolve display handles without exposing the backing account IDs."""
    identifier = document.get("attribution_id")
    if not identifier:
        return attribution.separate(document)
    stored = db.execute("SELECT label,sources FROM problem_attributions WHERE id=?", (identifier,)).fetchone()
    if not stored:
        raise RuntimeError("Missing problem attribution")
    credits = db.execute("""SELECT c.*,u.last_handle FROM problem_credits c
                            LEFT JOIN problem_credit_accounts u USING(account_id)
                            WHERE c.attribution_id=? ORDER BY position""", (identifier,)).fetchall()
    ids = list({r["account_id"] for r in credits if r["account_id"]})
    profiles = {}
    for i in range(0, len(ids), 100):
        profiles.update(sso.public_profiles(ids[i:i+100]))
    result = []
    for row in credits:
        account_id, name = row["account_id"], row["external_name"]
        if account_id:
            handle = (profiles.get(account_id) or {}).get("handle") or row["last_handle"]
            if identities is not None:
                identities[handle.casefold()] = (account_id, handle)
            name = "@" + handle
        result.append({"kind": row["role"], "name": name})
    return {"label": stored["label"], "sources": json.loads(stored["sources"]), "credits": result}


def default_source(info, document, ref):
    return info["sources"].get(document.get("default_language") or "ko", citation(ref))


def migrate_one(db, row, document, label):
    if "attribution_id" in document:
        return
    info = attribution.separate(document)
    origin = document.get("contest_import") or {}
    contest_id = origin.get("contest_id") if row["source_kind"] == "contest" else None
    ref = register(db, label, contest_id=contest_id) if label else None
    save(db, document, info, ref)
