from .user_rating import account_badges, tiered
from .operator_badges import PUBLIC_AUTHOR_SQL, marked_row
from .temporary_workspaces import directory as temporary_directory
from collections import OrderedDict
from dataclasses import dataclass
import base64
import hashlib
import hmac
import json
import re
import tempfile
import threading
import time
import zipfile
from uuid import uuid4
from .statement_cache import read_image
from .archive_storage import archive_path, store_archive
from pathlib import Path
from sqlite3 import Connection
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path as RoutePath, Query, Request, Response
from pydantic import BaseModel, EmailStr, Field, TypeAdapter, ValidationError
from starlette.concurrency import run_in_threadpool

from . import core_judge, revisions, sso, statistics, submission_sharing, upstream
from .auth import ProblemsUser, optional_problems_user, require_problems_user, require_reviewer
from .attribution import META, contributors, initial_attribution, split_note
from . import source_browse, source_registry, source_selection
from . import algorithm_topics, catalog_algorithms, difficulty
from .community_visibility import community_db, problem_contributors
from .config import settings
from .db import connect, get_db, now


router = APIRouter()
Db = Annotated[Connection, Depends(get_db)]
ProblemId = Annotated[int, RoutePath(ge=1, le=2**63 - 1)]
Reviewer = Annotated[ProblemsUser, Depends(require_reviewer)]
SourceId = Annotated[str, Query(pattern=r"^[a-f0-9]{32}$")]
ASSET = re.compile(r"asset://(asset-[0-9]+)")
MAX_PACKAGE = 2 * 1024**3
CHUNK = 1024 * 1024
UPLOADS = threading.BoundedSemaphore(2)
EMAIL = TypeAdapter(EmailStr)
EDITOR_PATH = "/editor/problems/publication-requests"
from .judge_catalog import ACTIVE_LANGUAGES, LEGACY_LANGUAGES, source_filename
SOURCE_NAMES = {language: source_filename(language) for language in ACTIVE_LANGUAGES}
SOURCE_NAMES.update({"python3":"Main.py", "c17":"Main.c", "java17":"Main.java"})

STATEMENT_LANGUAGE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,99}$")
CatalogSort = Literal[
    "number", "number_desc", "difficulty_asc", "difficulty_desc",
    "oldest", "latest", "least_popular", "popular", "least_missed", "most_missed",
    "submissions_asc", "submissions_desc", "accepted_asc", "accepted_desc",
    "solved_asc", "solved_desc", "acceptance_rate_asc", "acceptance_rate_desc",
    "attempted_asc", "attempted_desc", "solve_rate_asc", "solve_rate_desc",
]
PUBLISHED_TIME = "COALESCE(julianday(p.reviewed_at), julianday(p.requested_at))"
PUBLISHED_ORDER = f"{PUBLISHED_TIME} DESC, p.id DESC"
COUNT_METRICS = {"submissions": "submissions", "accepted": "accepted",
                 "solved": "solved_count", "attempted": "attempted_count"}


class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    note: str = Field(default="", max_length=2000)


def signed_editor(request: Request):
    secret = settings.editor_secret.get_secret_value() if settings.editor_secret else ""
    if len(secret) < 32:
        raise HTTPException(503, detail={"code": "editor_bridge_disabled", "message": "Editor 연동이 설정되지 않았습니다."})
    stamp = request.headers.get("x-editor-timestamp", "")
    nonce = request.headers.get("x-editor-nonce", "")
    identity = request.headers.get("x-editor-identity", "")
    digest = request.headers.get("x-editor-content-sha256", "")
    signature = request.headers.get("x-editor-signature", "")
    invalid = HTTPException(401, detail={"code": "editor_signature_invalid", "message": "Editor 요청을 인증할 수 없습니다."})
    if (not re.fullmatch(r"\d{10}", stamp) or abs(int(stamp) - time.time()) > 90
            or not re.fullmatch(r"[a-f0-9]{32}", nonce)
            or not re.fullmatch(r"[a-f0-9]{64}", digest) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not 1 <= len(identity) <= 512):
        raise invalid
    path = request.url.path + ("?" + request.url.query if request.url.query else "")
    payload = "\n".join(("zoj-editor-problems-v1", request.method, path, stamp, nonce, identity, digest))
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise invalid
    try:
        email = base64.b64decode(identity + "=" * (-len(identity) % 4), altchars=b"-_", validate=True).decode()
        email = str(EMAIL.validate_python(email)).lower()
    except (ValueError, UnicodeError, ValidationError):
        raise invalid
    with connect() as db:
        db.execute("DELETE FROM editor_nonces WHERE expires_at < ?", (int(time.time()),))
        result = db.execute("INSERT OR IGNORE INTO editor_nonces VALUES (?,?)", (nonce, int(time.time()) + 180))
        if result.rowcount != 1:
            raise HTTPException(401, detail={"code": "editor_signature_replayed", "message": "이미 처리한 Editor 요청입니다."})
    return email, digest


def publish_response(row):
    return {
        "id": str(row["id"]), "title": row["title"], "status": row["status"],
        "source_revision": row["source_revision"], "created_at": row["requested_at"],
        "review_note": row["review_note"],
        "problem_id": str(row["id"]) if row["status"] == "approved" else None,
    }


@router.get("/me/publications")
def my_publications(
    db: Db,
    viewer: Annotated[ProblemsUser, Depends(require_problems_user)],
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
):
    scope = "WHERE source_kind = 'editor' AND author_id = ?"
    total = db.execute("SELECT count(*) FROM publications " + scope, (viewer.account_id,)).fetchone()[0]
    rows = db.execute(
        "SELECT id,source_id,source_revision,title,status,requested_at,review_note FROM publications " + scope + " ORDER BY id DESC LIMIT ? OFFSET ?",
        (viewer.account_id, limit, offset),
    ).fetchall()
    return {
        "items": [
            {**publish_response(row), "source_problem_id": row["source_id"]}
            for row in rows
        ],
        "total": total,
    }


def publishing_account(email):
    if not sso.enabled():
        return upstream.request("/author", "POST", json={"email": email})
    try:
        author = sso.call("accounts/by-email", {"email": email})
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        author = None
    if not author or not author.get("handle"):
        raise HTTPException(409, detail={
            "code": "problems_handle_required", "message": "ZOJ 아이디를 먼저 등록해 주세요.",
        })
    return author


@router.get(EDITOR_PATH)
def author_requests(source_problem_id: SourceId, auth=Depends(signed_editor),
                    source_query: Annotated[str | None, Query(max_length=200)] = None,
                    contributor_prefix: Annotated[str | None, Query(pattern=r"^[a-z0-9_.]{2,24}$")] = None):
    email, digest = auth
    if digest != hashlib.sha256(b"").hexdigest():
        raise HTTPException(401, detail="요청 본문이 서명과 일치하지 않습니다.")
    try:
        author = publishing_account(email)
    except HTTPException as exc:
        if exc.status_code == 409:
            return {"data": {"requests": []}}
        raise
    if source_query is not None:
        with connect() as db:
            return {"data": source_selection.search(db, source_query, external_only=True)}
    if contributor_prefix is not None:
        return {"data": source_registry.search(contributor_prefix)}
    with connect() as db:
        rows = db.execute(
            """SELECT * FROM publications WHERE source_kind='editor' AND source_id=? AND author_id=?
               ORDER BY id DESC LIMIT 100""", (source_problem_id, author["account_id"]),
        ).fetchall()
    return {"data": {"requests": [publish_response(row) for row in rows], "author_handle": author["handle"]}}


def published_editor_source(db, source_id, *, exclude=-1):
    # A Contest import keeps its original provenance after an Editor update.
    # Its approved source-project link must reserve the same public ID too.
    return db.execute(
        """SELECT 1 FROM publications WHERE status='approved' AND id!=? AND
           ((source_kind='editor' AND source_id=?) OR id IN
             (SELECT problem_id FROM problem_update_requests WHERE source_problem_id=? AND status='approved'))""",
        (exclude, source_id, source_id),
    ).fetchone() is not None


def prepare_request(path, digest, source_id, revision, author, contest_title=None, contest_id=None, source_url=None,
                    credit_author=None, author_handles="", reviewer_handles="", source_path=None):
    from .publication_updates import author_access
    author_access(author)
    with connect() as db:
        previous = db.execute(
            """SELECT * FROM publications WHERE source_kind='editor' AND source_id=?
                AND source_revision=? AND digest=?""", (source_id, revision, digest),
        ).fetchone()
        if previous:
            if previous["author_id"] != author["account_id"]:
                raise HTTPException(409, detail="같은 개정의 공개 요청이 이미 있습니다.")
            return publish_response(previous)
        # A first-publication upload has no approved base. Never infer it from
        # the current public version or turn an old project into an update.
        if published_editor_source(db, source_id):
            raise HTTPException(409, "이미 공개된 문제입니다. 문제집에서 최신 승인본을 에디터로 열어 수정해 주세요.")

    with path.open("rb") as source:
        if core_judge.enabled():
            spec = core_judge.validate_package(source)
        else:
            spec = upstream.request("/package/validate", "POST", timeout=120,
                                    headers={"Content-Type": "application/zip"},
                                    content=iter(lambda: source.read(CHUNK), b""))
    from .catalog_migration import normalize_spec
    spec = normalize_spec(spec)
    spec_document = spec["document"]
    selection = source_selection.parse(source_path) if source_path is not None else source_selection.Selection()
    if any(section.reference_url or (section.division_id and not contest_id) for section in selection.entries):
        raise HTTPException(422, "부문과 출처를 확인해 주세요.")
    info = initial_attribution(spec_document, author["handle"], contest_title or selection.source_id, credit_author=credit_author,
                               authors=author_handles, reviewers=reviewer_handles)
    identities = source_registry.publication_accounts(author, info["credits"])
    if ((contest_id or source_url) and not contest_title) or (contest_id and source_url):
        raise HTTPException(422, "대회 출처를 확인해 주세요.")
    catalog_algorithms.attach_editor_tags(path, spec_document)
    store_archive(path, digest)
    # Initial publications can spend minutes validating the package too. A
    # suspended account must not gain a new pending request from stale identity.
    author_access(author)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            """SELECT * FROM publications WHERE source_kind='editor' AND source_id=?
                AND source_revision=? AND digest=?""", (source_id, revision, digest),
        ).fetchone()
        if previous:
            if previous["author_id"] != author["account_id"]:
                raise HTTPException(409, detail="같은 개정의 공개 요청이 이미 있습니다.")
            return publish_response(previous)
        if published_editor_source(db, source_id):
            raise HTTPException(409, detail="검증 중 원본 문제가 공개되었습니다. 다시 수정 요청을 보내 주세요.")
        ref = None
        if contest_title or source_path is not None:
            ref = source_selection.resolve(db, selection, title=contest_title, contest_id=contest_id, url=source_url)
        source_registry.save(db, spec_document, info, ref, identities=identities)
        cursor = db.execute(
            """INSERT INTO publications
               (source_kind,source_id,source_revision,digest,author_id,author_name,title,document,judge_spec,requested_at)
               VALUES ('editor',?,?,?,?,?,?,?,?,?)""",
            (source_id, revision, digest, author["account_id"], author["handle"], spec_document["title"],
             json.dumps(spec_document, ensure_ascii=False), json.dumps(spec["judge"], ensure_ascii=False), now()),
        )
        if ref:
            source_selection.attach(db, cursor.lastrowid, ref, selection)
        revisions.ensure_current_revision(db, cursor.lastrowid)
        row = db.execute("SELECT * FROM publications WHERE id=?", (cursor.lastrowid,)).fetchone()
        return publish_response(row)


@router.post(EDITOR_PATH, status_code=202)
async def request_publication(
    request: Request, source_problem_id: SourceId,
    source_revision: Annotated[int, Query(ge=0, le=2**31 - 1)], auth=Depends(signed_editor),
    contest_title: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    contest_id: Annotated[str | None, Query(pattern=r"^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$")] = None,
    source_url: Annotated[str | None, Query(min_length=1, max_length=1000)] = None,
    source_path: Annotated[str | None, Query(max_length=6000)] = None,
    credit_author: bool | None = None,
    author_handles: Annotated[str, Query(max_length=1249)] = "",
    reviewer_handles: Annotated[str, Query(max_length=1249)] = "",
):
    email, expected = auth
    if request.headers.get("content-type", "").split(";")[0] != "application/zip":
        raise HTTPException(415, detail="검증된 ZOJ ZIP을 전송해 주세요.")
    if not UPLOADS.acquire(blocking=False):
        raise HTTPException(429, detail="문제 공개 요청을 처리 중입니다. 잠시 후 다시 시도하세요.")
    try:
        author = await run_in_threadpool(publishing_account, email)
        with temporary_directory() as directory:
            path = Path(directory) / "upload.zip"
            digest = hashlib.sha256()
            size = 0
            with path.open("wb") as target:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_PACKAGE:
                        raise HTTPException(413, detail="ZOJ ZIP은 2 GiB까지 전송할 수 있습니다.")
                    digest.update(chunk)
                    await run_in_threadpool(target.write, chunk)
            if not hmac.compare_digest(digest.hexdigest(), expected):
                raise HTTPException(401, detail="ZIP이 서명한 내용과 일치하지 않습니다.")
            result = await run_in_threadpool(
                prepare_request, path, expected, source_problem_id, source_revision, author, contest_title, contest_id,
                source_url, credit_author, author_handles, reviewer_handles, source_path,
            )
            return {"data": result}
    finally:
        UPLOADS.release()


def programming_languages(document):
    languages = document.get("languages")
    if not isinstance(languages, list):
        return []
    return list(dict.fromkeys(code for code in languages if isinstance(code, str) and code in ACTIVE_LANGUAGES))


def language_resource_limits(spec, languages):
    stored = spec.get("language_resource_limits")
    if not isinstance(stored, dict):
        return {}
    limits = {}
    for language in languages:
        setting = stored.get(language)
        if not isinstance(setting, dict):
            continue
        cleaned = {
            field: setting[field]
            for field, low, high in (("time_limit_ms", 100, 10000), ("memory_limit_mb", 16, 1024))
            if type(setting.get(field)) is int and low <= setting[field] <= high
        }
        if type(setting.get("disable_auto_adjustment")) is bool:
            cleaned["disable_auto_adjustment"] = setting["disable_auto_adjustment"]
        if cleaned:
            limits[language] = cleaned
    return limits


def effective_language_limits(spec, languages):
    stored = spec.get("effective_language_limits")
    if not isinstance(stored, dict):
        return {}
    limits = {}
    for language in languages:
        setting = stored.get(language)
        if not isinstance(setting, dict):
            continue
        time = setting.get("time_limit_ms")
        memory = setting.get("memory_limit_mb")
        automatic = setting.get("automatic_adjustment")
        if (
            type(time) is int and 100 <= time <= 2**31 - 1
            and type(memory) is int and 16 <= memory <= 2**31 - 1
            and type(automatic) is bool
        ):
            limits[language] = {"time_limit_ms": time, "memory_limit_mb": memory, "automatic_adjustment": automatic}
    return limits


def configured_judge():
    token = settings.core_judge_token if core_judge.enabled() else settings.judge_token
    return token is not None and len(token.get_secret_value()) >= 32


def can_judge(row, spec, languages):
    return _judge_available(row, _has_judge_inputs(spec), languages)


def _judge_available(row, ready, languages):
    return (row["status"] == "approved" and bool(languages) and ready and configured_judge()
            and archive_path(row["digest"]).is_file())


def _has_judge_inputs(spec):
    cases, resources = spec.get("testcases"), spec.get("resources")
    return (
        isinstance(cases, list) and bool(cases) and isinstance(resources, list)
        and isinstance(spec.get("subtasks"), list) and isinstance(spec.get("language_resource_limits"), dict)
        and any(isinstance(item, dict) and item.get("role") == "checker" for item in resources)
    )


def public_difficulty(value):
    """Expose only a supported tier and optional rank from the public problem."""
    if isinstance(value, str) and re.fullmatch(
        r"(?:브론즈|실버|골드|플래티넘|다이아(?:몬드)?|루비|마스터|bronze|silver|gold|platinum|diamond|ruby|master)"
        r"(?: (?:I{1,3}|IV|V|[1-5]))?", value.strip(), re.IGNORECASE,
    ):
        return value.strip()
    return None


def difficulty_fields(value, provisional):
    """Only explicitly provisional public ratings get the clock badge."""
    grade = public_difficulty(value)
    fields = {"difficulty": grade}
    if provisional is True and (value is None or grade is not None):
        fields["difficulty_provisional"] = True
    return fields


def _translations(document):
    translations = document.get("translations")
    return {
        language: item for language, item in translations.items()
        if STATEMENT_LANGUAGE.fullmatch(language) and isinstance(item, dict)
    } if isinstance(translations, dict) else {}


@dataclass(frozen=True)
class SummaryFields:
    public: dict
    contest_title: str | None
    has_judge_inputs: bool
    label_override: str | None = None


def _summary_fields(document, spec, label=None) -> SummaryFields:
    """Only revision-owned metadata. Never retain statements, tests, scores or user data."""
    languages = programming_languages(document)
    default_language = document.get("default_language")
    translations = _translations(document)
    statement_languages = [
        language for language, item in translations.items() if isinstance(item.get("statement"), str) and item["statement"].strip()
    ]
    if (
        isinstance(default_language, str) and STATEMENT_LANGUAGE.fullmatch(default_language)
        and isinstance(document.get("statement"), str) and document["statement"].strip()
        and default_language not in statement_languages
    ):
        statement_languages.insert(0, default_language)
    subtasks = spec.get("subtasks")
    resources = spec.get("resources")
    origin = document.get("contest_import")
    contest_title = origin.get("contest_title") if isinstance(origin, dict) else None
    return SummaryFields({
        "time_limit_ms": document["time_limit_ms"], "memory_limit_mb": document["memory_limit_mb"],
        "interactive": isinstance(resources, list) and any(
            isinstance(item, dict) and item.get("role") == "interactor" for item in resources
        ),
        "score_mode": ("ioi" if subtasks else "acm") if isinstance(subtasks, list) else None,
        **difficulty_fields(document.get("difficulty"), document.get("difficulty_provisional")),
        "max_score": submission_sharing.maximum_score(spec),
        "languages": languages, "statement_languages": statement_languages,
    }, contest_title if isinstance(contest_title, str) else None, _has_judge_inputs(spec),
        label if document.get("attribution_id") else document.get("attribution", {}).get("label", label))


def card_label(row, fields):
    if fields.label_override is not None:
        return fields.label_override or None
    return fields.contest_title if row["source_kind"] == "contest" else None


def _summary(row, fields, *, judging_enabled, review=False, stats=None, progress=None):
    static = fields.public
    counts = dict.fromkeys(("submission_count", "accepted_count", "attempted_count", "solved_count"), 0) | (stats or {})
    value = {
        **static,
        "id": str(row["id"]), "title": row["title"], "created_at": row["requested_at"],
        "revision": row["revision_number"] or 1,
        "revision_id": str(row["current_revision_id"]) if row["current_revision_id"] is not None else None,
        "revision_created_at": row["revision_created_at"] or row["reviewed_at"] or row["requested_at"],
        "author_name": row["author_name"],
        "source_label": card_label(row, fields),
        "source_kind": row["source_kind"] if row["source_kind"] in {"editor", "contest"} else None,
        "published_at": (row["reviewed_at"] or row["requested_at"]) if row["status"] == "approved" else None,
        "my_status": None, "my_score": None, "my_score_max": None, "has_solved": False,
        **(progress or {}),
        "judging_enabled": judging_enabled,
        **counts,
        "acceptance_rate": statistics.acceptance_rate(counts["submission_count"], counts["accepted_count"]),
    }
    if "recent_submission_count" in row.keys():
        value.update({key: row[key] for key in ("recent_submission_count", "recent_accepted_count", "recent_attempted_count")})
        value["recent_acceptance_rate"] = statistics.acceptance_rate(row["recent_submission_count"], row["recent_accepted_count"])
    if review:
        value.update(status=row["status"], requested_at=row["requested_at"],
                     reviewed_at=row["reviewed_at"], review_note=row["review_note"], source_revision=row["source_revision"])
    return value


def view(row, *, db=None, full=False, review=False, stats=None, progress=None, reports=()):
    if db is None:
        with connect() as connection:
            return view(row, db=connection, full=full, review=review, stats=stats, progress=progress, reports=reports)
    document = json.loads(row["document"])
    spec = json.loads(row["judge_spec"])
    media = document.get("assets", {})

    def rewrite(text):
        return ASSET.sub(lambda m: asset_url(row, m[1], review) if m[1] in media else m[0], text)

    info = source_registry.load(db, document)
    ref = source_registry.reference(db, document)
    label = info["label"] if info["label"] is not None else (ref and ref["title"])
    fields = _summary_fields(document, spec, label)
    languages = fields.public["languages"]
    value = _summary(row, fields, judging_enabled=can_judge(row, spec, languages),
                     review=review, stats=stats, progress=progress)
    if full:
        if not review:
            source_browse.attach_paths(db, [value])
        sources = info["sources"]
        value["contributors"] = contributors(info, reports)
        translations = _translations(document)
        value["algorithms"] = catalog_algorithms.for_problem(row, document)
        value["default_language"] = document.get("default_language")
        value.update(parse_statement(document.get("statement") or "", rewrite,
                                     source=source_registry.default_source(info, document, ref)))
        value["statement_translations"] = {}
        for language, item in translations.items():
            translated = parse_statement(item.get("statement") or "", rewrite, source=sources.get(language))
            if language not in sources and not translated["source"]:
                translated["source"] = value["source"]
            value["statement_translations"][language] = {"title": item.get("title") or "", **translated}
        if not review:
            source_browse.omit_repeated_edition(db, value)
        value["language_resource_limits"] = language_resource_limits(spec, languages)
        value["effective_language_limits"] = effective_language_limits(spec, languages)
    return value


def parse_statement(statement, rewrite, *, source=None):
    metadata = {}
    match = META.match(statement)
    if match:
        try:
            value = json.loads(match[1])
            if isinstance(value, dict):
                metadata = value
        except ValueError:
            pass
        statement = statement[match.end():]
    def example(item):
        result = {key: rewrite(str(item.get(key) or "")) for key in ("input", "output", "note")}
        if re.fullmatch(r"(?:(?:공식\s*)?예제|(?:official\s+)?sample(?:\s+case)?)\s*(?:#?\d+)?[.:]?",
                        result["note"].strip(), re.IGNORECASE):
            result["note"] = ""
        return result

    examples = metadata.get("examples")
    note, original = split_note(str(metadata.get("note") or ""))
    return {
        "source": rewrite(original if source is None else source),
        "description": rewrite(statement), "input": rewrite(str(metadata.get("inputDescription") or "")),
        "output": rewrite(str(metadata.get("outputDescription") or "")), "note": rewrite(note),
        "examples": [
            example(item) for item in examples if isinstance(item, dict)
        ] if isinstance(examples, list) else [],
    }


def asset_url(row, asset, review):
    version = row["revision_number"] if row["current_revision_id"] is not None else None
    suffix = f"/revisions/{version}" if version is not None else ""
    url = f"{str(settings.public_api).rstrip('/')}/problems/{row['id']}{suffix}/assets/{asset}"
    if review and row["status"] != "approved":
        deadline = int(time.time()) + 600
        url += f"?expires={deadline}&signature={asset_signature(row['id'], asset, deadline, revision=version)}"
    return url


def asset_signature(problem_id, asset, deadline, *, revision=None):
    secret = settings.editor_secret.get_secret_value() if settings.editor_secret else ""
    if len(secret) < 32:
        raise HTTPException(503, detail="검토 이미지 설정을 확인해 주세요.")
    version = f":revision:{revision}" if revision is not None else ""
    return hmac.new(secret.encode(), f"review-asset:{problem_id}{version}:{asset}:{deadline}".encode(), hashlib.sha256).hexdigest()


def _bookmark_books(db, viewer):
    # Workbook IDs normally use UUIDv4. A custom UUIDv8 marks system-created
    # sets so that a hand-made collection with the same title is never edited.
    return [row[0] for row in db.execute(
        """SELECT id FROM workbooks WHERE author_account_id=? AND group_id IS NULL
             AND visibility='private' AND substr(id,13,1)='8' AND title='북마크'
             ORDER BY created_at DESC, id""", (viewer.account_id,))]


def _bookmarks(db, viewer):
    books = _bookmark_books(db, viewer)
    return [str(row[0]) for row in db.execute(
        """SELECT DISTINCT problem_id FROM workbook_problems JOIN publications ON publications.id=problem_id
             WHERE status='approved' AND workbook_id IN (SELECT value FROM json_each(?))
             ORDER BY problem_id""", (json.dumps(books),))]


@router.get("/me/bookmarks")
def bookmarks(db: Db, viewer: Annotated[ProblemsUser, Depends(require_problems_user)]):
    db.execute("BEGIN")
    return _bookmarks(db, viewer)


@router.put("/problems/{problem_id}/bookmark")
@router.delete("/problems/{problem_id}/bookmark")
def edit_bookmark(problem_id: ProblemId, request: Request, db: Db,
                  viewer: Annotated[ProblemsUser, Depends(require_problems_user)]):
    db.execute("BEGIN IMMEDIATE")
    find_problem(db, problem_id)
    adding = request.method == "PUT"
    books = _bookmark_books(db, viewer)
    present = [row[0] for row in db.execute(
        """SELECT workbook_id FROM workbook_problems WHERE problem_id=?
           AND workbook_id IN (SELECT value FROM json_each(?))""", (problem_id, json.dumps(books)))]
    date = now()
    if adding and not present:
        for book in books:
            count, position = db.execute(
                "SELECT count(*),coalesce(max(position),-1)+1 FROM workbook_problems WHERE workbook_id=?",
                (book,)).fetchone()
            if count < 200:
                break
        else:
            raw = uuid4().hex
            book, position = raw[:12] + "8" + raw[13:], 0
            db.execute("""INSERT INTO workbooks(id,author_account_id,author_handle,title,description,visibility,
                       created_at,updated_at) VALUES (?,?,?,'북마크','문제 목록에서 저장한 문제','private',?,?)""",
                       (book, viewer.account_id, viewer.handle, date, date))
        db.execute("INSERT INTO workbook_problems(workbook_id,problem_id,position) VALUES(?,?,?)",
                   (book, problem_id, position))
        db.execute("UPDATE workbooks SET updated_at=? WHERE id=?", (date, book))
    elif not adding:
        for book in present:
            db.execute("DELETE FROM workbook_problems WHERE workbook_id=? AND problem_id=?", (book, problem_id))
            db.execute("UPDATE workbooks SET updated_at=? WHERE id=?", (date, book))
    result = _bookmarks(db, viewer)
    db.commit()
    return result


def _attempted(db, viewer):
    return [r[0] for r in db.execute(
        "SELECT DISTINCT problem_id FROM submissions WHERE account_id=?", (viewer.account_id,))]


def _solved(db, viewer, attempted):
    # Use the same pinned revision and full-score rules as the visible badges.
    solved = set()
    for i in range(0, len(attempted), 300):
        progress = submission_sharing.personal_progress(db, attempted[i:i+300], viewer)
        solved.update(pid for pid, item in progress.items() if item["has_solved"])
    return solved


@router.get("/algorithm-topics")
def topic_overview(db: Db, response: Response,
                   viewer: Annotated[ProblemsUser | None, Depends(optional_problems_user)] = None):
    response.headers["Cache-Control"] = "private, no-store"
    db.execute("BEGIN")
    solved = _solved(db, viewer, _attempted(db, viewer)) if viewer and viewer.handle else None
    return algorithm_topics.summary(db, solved)


@router.get("/problem-sources")
def source_overview(db: Db, response: Response,
                    viewer: Annotated[ProblemsUser | None, Depends(optional_problems_user)] = None):
    response.headers["Cache-Control"] = "private, no-store"
    db.execute("BEGIN")
    solved = _solved(db, viewer, _attempted(db, viewer)) if viewer and viewer.handle else None
    return source_browse.overview(db, solved)


SourceFilters = Annotated[dict, Depends(source_browse.filters)]


def _catalog_state(db, viewer, state):
    if viewer is None:
        raise HTTPException(401, detail="로그인이 필요합니다.")
    if state == "marked":
        return " AND p.id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))", (json.dumps(_bookmarks(db, viewer)),)
    attempted = _attempted(db, viewer)
    if state == "unsubmitted":
        return " AND p.id NOT IN (SELECT value FROM json_each(?))", (json.dumps(attempted),)
    solved = _solved(db, viewer, attempted)
    matches = [pid for pid in attempted if (pid in solved) == (state != "attempted")]
    operator = "NOT IN" if state == "unsolved" else "IN"
    return f" AND p.id {operator} (SELECT value FROM json_each(?))", (json.dumps(matches),)


@router.get("/problem-algorithms")
def algorithm_options(details: bool = False):
    if details:
        return catalog_algorithms.OPTIONS
    return [{"id": key, "label": label} for key, label in catalog_algorithms.LABELS.items()]


Level = Annotated[int | None, Query(ge=0, le=difficulty.MAX_LEVEL)]
Topic = Annotated[str, Query(max_length=64)]
CatalogState = Literal["", "solved", "attempted", "unsolved", "unsubmitted", "marked"]


def catalog_scope(db, viewer, state, q, algorithm, algorithm_match, min_level, max_level,
                  sort="number", topic="", *, exclude="", sources=None):
    topic_tags = algorithm_topics.get(topic)["tags"] if topic else ()
    db.execute("BEGIN")
    where, arguments = catalog_algorithms.predicate(db, algorithm, algorithm_match, topic_tags, exclude)
    if q.strip() or sources:
        clause, params = source_browse.predicate(db, q, sources)
        where += clause
        arguments += params
    if state:
        clause, params = _catalog_state(db, viewer, state)
        where += clause
        arguments += params
    tier_join, level = "", ""
    bounded = min_level is not None or max_level is not None
    if bounded or sort in ("difficulty_asc", "difficulty_desc"):
        low = min_level if min_level is not None else 1
        high = max_level if max_level is not None else difficulty.MAX_LEVEL
        if low > high or (low == 0 and high != 0):
            raise HTTPException(422, "난이도 범위를 확인해 주세요.")
        tier_join, level, _ = difficulty.catalog_tiers(db)
        if high == 0:
            where += f" AND {level} IS NULL"
        elif bounded:
            where += f" AND {level} BETWEEN ? AND ?"
            arguments += (low, high)
    return where, arguments, tier_join, level


@router.get("/problems")
def catalog(
    db: Db, q: Annotated[str, Query(max_length=120)] = "",
    algorithm: Annotated[str, Query(max_length=800)] = "", algorithm_match: Literal["all", "any"] = "all",
    limit: Annotated[int, Query(ge=1, le=1000)] = 50, offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
    state: CatalogState = "",
    exclude_algorithm: Annotated[str, Query(max_length=800)] = "",
    sort: CatalogSort = "number", days: Annotated[int, Query(ge=1, le=365)] = 30,
    min_level: Level = None, max_level: Level = None, topic: Topic = "", sources: SourceFilters = None,
    viewer: Annotated[ProblemsUser | None, Depends(optional_problems_user)] = None,
):
    scope = catalog_scope(
        db, viewer, state, q, algorithm, algorithm_match, min_level, max_level, sort, topic,
        exclude=exclude_algorithm, sources=sources)
    result = catalog_page(db, scope, sort, days, limit, offset, viewer)
    if topic:
        result["topic_title"] = algorithm_topics.get(topic)["title"]
    return result


def catalog_page(db, scope, sort, days, limit, offset, viewer=None):
    where, arguments, tier_join, level = scope
    total = db.execute("SELECT count(*) FROM publications AS p" + tier_join +
                       " WHERE p.status = 'approved'" + where, arguments).fetchone()[0]
    rows = catalog_rows(db, sort=sort, period=statistics.window(days), where=where, arguments=arguments,
                        limit=limit, offset=offset, tier_join=tier_join, level=level)
    return {"items": summaries(db, rows, viewer=viewer), "total": total}


# Keep the sort and page selection independent of large JSON columns.
SUMMARY_COLUMNS = """p.id, p.current_revision_id, p.revision_number, p.revision_created_at, p.digest,
                     p.status, p.title, p.author_name, p.source_kind, p.source_id, p.requested_at, p.reviewed_at"""


def catalog_rows(db, *, sort, period, limit, offset=0, where="", arguments=(), ranked_only=False,
                 tier_join="", level=""):
    eligible = " WHERE p.status = 'approved'" + where
    fields, cte, join, parameters = SUMMARY_COLUMNS, "", "", ()
    ordering = {"number": "p.id ASC", "number_desc": "p.id DESC",
                "oldest": f"{PUBLISHED_TIME} ASC, p.id ASC"}.get(sort, PUBLISHED_ORDER)
    if sort in ("difficulty_asc", "difficulty_desc"):
        direction = "ASC" if sort == "difficulty_asc" else "DESC"
        # Avoid sorting thousands of large statements. Fetch only the selected page.
        return db.execute(f"""
            WITH page AS MATERIALIZED (
              SELECT p.id, {level} AS rank_level FROM publications AS p{tier_join}{eligible}
              ORDER BY rank_level {direction} NULLS LAST, p.id ASC LIMIT ? OFFSET ?
            )
            SELECT {SUMMARY_COLUMNS} FROM page JOIN publications p ON p.id=page.id
            ORDER BY page.rank_level {direction} NULLS LAST, p.id ASC""", (*arguments, limit, offset)).fetchall()
    metric, _, direction = sort.rpartition("_")
    if metric in COUNT_METRICS or metric in {"acceptance_rate", "solve_rate"}:
        # Aggregate before ordering/pagination. These are people, not attempts,
        # and a problem without a judged attempt has no success percentage.
        cte = f"""WITH people AS (
            SELECT problem_id,COUNT(*) AS submissions,COUNT(*) FILTER (WHERE status='accepted') AS accepted,
                   COUNT(DISTINCT account_id) AS attempted_count,
                   COUNT(DISTINCT account_id) FILTER (WHERE status='accepted') AS solved_count
            FROM submissions WHERE status IN {statistics.JUDGED_SQL} GROUP BY problem_id
        )"""
        join = " LEFT JOIN people ON people.problem_id=p.id"
        direction = "ASC" if direction == "asc" else "DESC"
        if metric in COUNT_METRICS:
            ordering = f"COALESCE(people.{COUNT_METRICS[metric]},0) {direction}, p.id ASC"
        else:
            fraction = ("people.accepted / NULLIF(people.submissions,0)" if metric == "acceptance_rate"
                        else "people.solved_count / NULLIF(people.attempted_count,0)")
            ordering = f"1.0 * {fraction} {direction} NULLS LAST, p.id ASC"
    if sort in {"least_popular", "popular", "least_missed", "most_missed"}:
        ascending = sort in {"least_popular", "least_missed"}
        direction = "ASC" if ascending else "DESC"
        cte, join, parameters = statistics.RECENT, " LEFT JOIN recent AS r ON r.problem_id = p.id", period
        fields += ", " + ", ".join(
            f"COALESCE(r.{metric}, 0) AS {metric}"
            for metric in ("recent_submission_count", "recent_accepted_count", "recent_attempted_count")
        )
        misses = "COALESCE(r.recent_submission_count - r.recent_accepted_count, 0)"
        if sort in {"least_popular", "popular"}:
            if ranked_only:
                eligible += " AND r.recent_submission_count > 0"
            ordering = f"recent_submission_count {direction}, recent_attempted_count {direction}, " + ordering
        else:
            if ranked_only:
                eligible += f" AND {misses} > 0"
            rate_order = "DESC" if ascending else "ASC"
            ordering = (
                f"{misses} {direction}, 1.0 * r.recent_accepted_count / r.recent_submission_count {rate_order} NULLS LAST, "
                + ordering
            )
    rows = db.execute(
        f"{cte} SELECT {fields} FROM publications AS p{join}{tier_join}{eligible} ORDER BY {ordering} LIMIT ? OFFSET ?",
        (*parameters, *arguments, limit, offset),
    )
    return rows.fetchall()


# Per-process bounded LRU. All list callers hold a read snapshot for the keys
# and the single batched fallback. A new revision gets a different key even
# when a statement-only edit kept the same package digest.
_FIELD_LIMIT = 8192
_field_cache = OrderedDict()
_field_lock = threading.Lock()


def summary_fields_for(db, rows):
    result = {}
    missing = {}
    with _field_lock:
        for row in rows:
            pid = row["id"]
            key = (settings.data_dir, pid, row["current_revision_id"], row["revision_created_at"], row["digest"])
            if key in _field_cache:
                result[pid] = _field_cache[key]
                _field_cache.move_to_end(key)
            else:
                missing[pid] = key
    if missing:
        # Stream large rows individually, without keeping the full page in memory.
        for row in db.execute("""SELECT p.id,document,judge_spec,coalesce(a.label,s.title) AS label
                              FROM publications p
                              LEFT JOIN problem_attributions a ON a.id=json_extract(p.document,'$.attribution_id')
                              LEFT JOIN problem_sources s ON s.id=a.source_id
                              WHERE p.id IN (SELECT value FROM json_each(?))""", (json.dumps(list(missing)),)):
            pid = row["id"]
            spec = json.loads(row["judge_spec"])
            result[pid] = _summary_fields(json.loads(row["document"]), spec, row["label"])
        with _field_lock:
            for pid, key in missing.items():
                if key[2] is not None:
                    _field_cache[key] = result[pid]
            while len(_field_cache) > _FIELD_LIMIT:
                _field_cache.popitem(last=False)
    return result


def page_views(db, rows, *, stats=None, progress=None, review=False):
    fields = summary_fields_for(db, rows)
    items = []
    for row in rows:
        pid = row["id"]
        card = fields[pid]
        available = _judge_available(row, card.has_judge_inputs, card.public["languages"])
        items.append(_summary(row, card, judging_enabled=available, review=review,
                              stats=(stats or {}).get(pid), progress=(progress or {}).get(pid)))
    return items


def summaries(db, rows, *, viewer=None):
    ids = [row["id"] for row in rows]
    counts = statistics.problem_statistics(db, ids)
    progress = submission_sharing.personal_progress(db, ids, viewer)
    items = difficulty.apply_assignments(page_views(db, rows, stats=counts, progress=progress))
    source_browse.attach_paths(db, items)
    return items


def find_problem(db, problem_id, *, reviewed=False):
    row = db.execute("SELECT * FROM publications WHERE id=?", (problem_id,)).fetchone()
    if row is None or (not reviewed and row["status"] != "approved"):
        raise HTTPException(404, detail="문제를 찾을 수 없습니다.")
    return row


@router.get("/problems/random")
def random_problem(db: Db, algorithm: Annotated[str, Query(max_length=800)] = "",
                   algorithm_match: Literal["all", "any"] = "all",
                   q: Annotated[str, Query(max_length=120)] = "", state: CatalogState = "",
                   min_level: Level = None, max_level: Level = None, topic: Topic = "", sources: SourceFilters = None,
                   viewer: Annotated[ProblemsUser | None, Depends(optional_problems_user)] = None):
    where, params, tier_join, _ = catalog_scope(
        db, viewer, state, q, algorithm, algorithm_match, min_level, max_level, topic=topic, sources=sources)
    row = db.execute(
        "SELECT p.id FROM publications AS p" + tier_join +
        " WHERE p.status = 'approved'" + where + " ORDER BY RANDOM() LIMIT 1", params
    ).fetchone()
    if row is None:
        raise HTTPException(404, detail="검색 조건에 맞는 문제가 없습니다.")
    return {"id": str(row["id"])}


def owns_source(row, account_id):
    return row["source_kind"] == "editor" and row["author_id"] == account_id


@router.get("/problems/{problem_id}")
def detail(problem_id: ProblemId, db: Annotated[Connection, Depends(community_db)],
           viewer: Annotated[ProblemsUser | None, Depends(optional_problems_user)] = None):
    db.execute("BEGIN")
    row = find_problem(db, problem_id)
    counts = statistics.problem_statistics(db, [problem_id])
    problem = view(row, db=db, full=True, stats=counts.get(problem_id), reports=problem_contributors(db, problem_id),
                   progress=submission_sharing.personal_progress(db, [problem_id], viewer).get(problem_id))
    problem["can_edit_source"] = bool(viewer and owns_source(row, viewer.account_id))
    difficulty.add_detail(db, row, problem, viewer)
    catalog_algorithms.apply_partner_metadata(problem, problem_id)
    problem.update(account_badges([row["author_id"]]).get(row["author_id"], {}))
    return problem | statistics.result_distribution(db, problem_id, scored=problem["score_mode"] == "ioi")


@router.put("/problems/{problem_id}/difficulty-vote", include_in_schema=False)
def submit_difficulty(problem_id: ProblemId, viewer: Annotated[ProblemsUser, Depends(require_problems_user)]):
    # Older tabs may still try to submit the retired ZOJ ballot.
    raise HTTPException(410, "ZOJ 난이도 평가가 종료되었습니다. solved.ac에서 기여해 주세요.")


@router.get("/problems/{problem_id}/records")
def records(
    problem_id: ProblemId,
    db: Db,
    sort: Literal["runtime", "memory", "length"] = "runtime",
    language: Annotated[str | None, Query(max_length=30)] = None,
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0, le=2**31 - 1),
):
    db.execute("BEGIN")
    problem = find_problem(db, problem_id)
    if language is not None and language not in SOURCE_NAMES:
        raise HTTPException(422, detail="지원하는 제출 언어를 선택해 주세요.")
    scored = bool(json.loads(problem["judge_spec"]).get("subtasks"))
    eligible = (
        f"status IN {statistics.JUDGED_SQL} AND score IS NOT NULL"
        if scored else "status = 'accepted'"
    )
    metric = {"runtime": "runtime_ms", "memory": "memory_kb", "length": "source_bytes"}[sort]
    order = ("score DESC, " if scored else "") + f"{metric} ASC NULLS LAST, created_at ASC, id ASC"
    args = (problem_id,) if language is None else (problem_id, language)
    condition = "AND language = ?" if language is not None else ""
    author = f"{PUBLIC_AUTHOR_SQL} AND length(author_handle) BETWEEN 3 AND 24 AND author_handle NOT GLOB '*[^a-z0-9_.]*'"
    rows = db.execute(
        f"""
        WITH qualifying AS (
            SELECT id, account_id, author_handle, language, score, runtime_ms,
                   memory_kb, length(CAST(source_code AS BLOB)) AS source_bytes, created_at
            FROM submissions
            WHERE problem_id = ? AND {author} AND {eligible} {condition}
        ), ranked AS (
            SELECT *, ROW_NUMBER() OVER (PARTITION BY account_id ORDER BY {order}) AS personal_rank
            FROM qualifying
        )
        SELECT account_id, author_handle, language, score, runtime_ms, memory_kb, source_bytes, created_at
        FROM ranked WHERE personal_rank = 1 ORDER BY {order} LIMIT ? OFFSET ?
        """,
        (*args, limit, offset),
    ).fetchall()
    total = db.execute(
        f"""SELECT COUNT(DISTINCT account_id) FROM submissions
            WHERE problem_id = ? AND {author} AND {eligible} {condition}""",
        args,
    ).fetchone()[0]
    return {"items": tiered(rows, lambda row: marked_row(row, "author_handle"), "account_id"), "total": total}


@router.get("/problems/{problem_id}/assets/{asset_id}")
def image(
    problem_id: ProblemId, asset_id: str, db: Db,
    expires: int = 0, signature: Annotated[str | None, Query(pattern=r"^[a-f0-9]{64}$")] = None,
):
    row = find_problem(db, problem_id, reviewed=True)
    revision = db.execute("SELECT * FROM problem_revisions WHERE id=?", (row["current_revision_id"],)).fetchone()
    document = json.loads(revision["document"] if revision else row["document"])
    digest = revision["asset_digest"] if revision else row["digest"]
    return _image_response(row, document, digest, asset_id, expires, signature, immutable=False)


@router.get("/problems/{problem_id}/revisions/{revision_number}/assets/{asset_id}")
def revision_image(
    problem_id: ProblemId, revision_number: Annotated[int, RoutePath(ge=1)], asset_id: str, db: Db,
    expires: int = 0, signature: Annotated[str | None, Query(pattern=r"^[a-f0-9]{64}$")] = None,
):
    row = find_problem(db, problem_id, reviewed=True)
    revision = db.execute("SELECT * FROM problem_revisions WHERE problem_id=? AND number=?",
                          (problem_id, revision_number)).fetchone()
    if not revision:
        raise HTTPException(404, detail="이미지 버전을 찾을 수 없습니다.")
    return _image_response(row, json.loads(revision["document"]), revision["asset_digest"], asset_id,
                           expires, signature, immutable=True, revision_number=revision_number)


def _image_response(row, document, digest, asset_id, expires, signature, *, immutable, revision_number=None):
    approved = row["status"] == "approved"
    if not approved and (
        not signature or expires < time.time()
        or not hmac.compare_digest(signature, asset_signature(row["id"], asset_id, expires, revision=revision_number))
    ):
        raise HTTPException(404, detail="공개된 이미지를 찾을 수 없습니다.")
    asset = document.get("assets", {}).get(asset_id)
    if not asset:
        raise HTTPException(404, detail="이미지를 찾을 수 없습니다.")
    content = read_image(archive_path(digest), asset["path"], approved=approved)
    return Response(content, media_type=asset["mime_type"], headers={
        "Cache-Control": ("public, max-age=86400, immutable" if immutable else "public, max-age=0, must-revalidate") if approved else "private, no-store",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/reviews")
def reviews(
    db: Db, reviewer: Reviewer,
    status: Literal["pending", "approved", "rejected"] = "pending",
    limit: Annotated[int, Query(ge=1, le=30)] = 15, offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    rows = db.execute(
        "SELECT * FROM publications WHERE status=? ORDER BY id DESC LIMIT ? OFFSET ?", (status, limit, offset),
    ).fetchall()
    return {"items": [view(row, db=db, full=True, review=True) for row in rows]}


@router.get("/reviews/{problem_id}")
def review_detail(problem_id: ProblemId, db: Db, reviewer: Reviewer):
    return view(find_problem(db, problem_id, reviewed=True), db=db, full=True, review=True)


@router.post("/reviews/{problem_id}")
def review_decision(problem_id: ProblemId, body: Decision, db: Db, reviewer: Reviewer):
    status = "approved" if body.decision == "approve" else "rejected"
    if status == "rejected" and not body.note.strip():
        raise HTTPException(422, detail="반려 사유를 입력해 주세요.")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    candidate = find_problem(db, problem_id, reviewed=True)
    if status == "approved" and candidate["source_kind"] == "editor" and published_editor_source(db, candidate["source_id"], exclude=problem_id):
        raise HTTPException(409, detail="이미 공개된 원본 문제입니다. 에디터에서 기존 문제의 수정 요청을 보내 주세요.")
    result = db.execute(
        """UPDATE publications SET status=?, reviewed_at=?, reviewer_id=?, review_note=?
           WHERE id=? AND status='pending'""",
        (status, now(), reviewer.account_id, body.note.strip(), problem_id),
    )
    if result.rowcount != 1:
        raise HTTPException(409, detail="이미 검토를 마쳤거나 존재하지 않는 공개 요청입니다.")
    revisions.ensure_current_revision(db, problem_id)
    db.commit()
    return view(find_problem(db, problem_id, reviewed=True), db=db, full=True, review=True)
