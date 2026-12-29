"""Private practice state. Keep autosaves off the judge queue's SQLite write lock."""
from contextlib import closing, contextmanager
import json
import shutil
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth import ProblemsUser, require_problems_user
from .config import settings
from .db import get_db
from .judge_catalog import ACTIVE_LANGUAGES
from .publications import ProblemId
from .submissions import CODE_LIMIT

router = APIRouter(tags=["practice"])
Member = Annotated[ProblemsUser, Depends(require_problems_user)]
Db = Annotated[sqlite3.Connection, Depends(get_db)]
Revision = Annotated[int, Field(ge=0, le=2**53 - 1)]


def _path():
    return (settings.data_dir / "practice.sqlite3").resolve()


def init_workspace():
    # Only the worker initializes persistent data, never a standby HTTP process.
    _path().touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(_path(), timeout=10)) as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS drafts (
                account_id TEXT NOT NULL, problem_id INTEGER NOT NULL,
                revision INTEGER NOT NULL, language TEXT NOT NULL, code TEXT NOT NULL,
                PRIMARY KEY(account_id, problem_id)
            );
            CREATE TABLE IF NOT EXISTS catalog_settings (
                account_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, page_size INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS preferences (
                account_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, settings TEXT NOT NULL
            );
        """)


@contextmanager
def _workspace(write=False):
    try:
        with closing(sqlite3.connect(_path().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
    except sqlite3.Error as exc:
        raise HTTPException(503, detail="풀이 저장소에 연결할 수 없습니다.") from exc


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: Revision
    language: str = Field(min_length=1, max_length=30)
    code: str = Field(max_length=CODE_LIMIT)

    @field_validator("code")
    @classmethod
    def check_size(cls, value):
        if len(value.encode("utf-8")) > CODE_LIMIT:
            raise ValueError("코드는 UTF-8 기준 1 MiB까지 저장할 수 있습니다.")
        return value

    @field_validator("language")
    @classmethod
    def check_language(cls, value):
        if value not in ACTIVE_LANGUAGES:
            raise ValueError("지원하지 않는 언어입니다.")
        return value


class Layout(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    ratio: float = Field(ge=20, le=80)
    statementHeight: float = Field(ge=160, le=100000)


class CatalogSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: Revision
    page_size: Literal[10, 20, 30, 50, 100]


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    revision: Revision
    code_public: bool = False
    accepted_only: bool = False
    statement_language: str = Field(default="", max_length=30, pattern=r"^[a-zA-Z0-9_-]*$")
    statement_font: int | None = Field(default=None, ge=12, le=28)
    editor_font: int = Field(default=14, ge=10, le=28)
    layout: Layout | None = None
    editor_height: float | None = Field(default=None, ge=220, le=100000)
    templates: dict[str, Literal["basic", "fast", "custom1", "custom2", "custom3", "custom4", "custom5"]] = Field(default_factory=dict)

    @field_validator("templates")
    @classmethod
    def check_templates(cls, value):
        if any(key not in ACTIVE_LANGUAGES for key in value):
            raise ValueError("지원하지 않는 언어입니다.")
        return value


def _require_problem(db, problem_id):
    if not db.execute("SELECT 1 FROM publications WHERE id=? AND status='approved'", (problem_id,)).fetchone():
        raise HTTPException(404, detail="문제를 찾을 수 없습니다.")


def _draft(db, account_id, problem_id):
    return db.execute("SELECT revision,language,code FROM drafts WHERE account_id=? AND problem_id=?",
                      (account_id, problem_id)).fetchone()


def _check_revision(row, revision):
    if revision != (row["revision"] if row else 0):
        raise HTTPException(409, detail="다른 화면에서 변경된 내용이 있습니다.")


@router.get("/problems/{problem_id}/draft")
def get_draft(problem_id: ProblemId, db: Db, member: Member):
    _require_problem(db, problem_id)
    with _workspace() as store:
        row = _draft(store, member.account_id, problem_id)
        return dict(row) if row else {"revision": 0, "language": None, "code": ""}


@router.put("/problems/{problem_id}/draft")
def save_draft(problem_id: ProblemId, db: Db, member: Member, body: Draft):
    _require_problem(db, problem_id)
    with _workspace(write=True) as store:
        row = _draft(store, member.account_id, problem_id)
        if row and (row["language"], row["code"]) == (body.language, body.code):
            return {"revision": row["revision"]}
        _check_revision(row, body.revision)
        if shutil.disk_usage(settings.data_dir).free < 1024**3:
            raise HTTPException(503, detail="풀이 저장 공간이 부족합니다.")
        store.execute("""INSERT INTO drafts(account_id,problem_id,revision,language,code) VALUES (?,?,?,?,?)
                         ON CONFLICT(account_id,problem_id) DO UPDATE SET
                         revision=excluded.revision, language=excluded.language, code=excluded.code""",
                      (member.account_id, problem_id, body.revision + 1, body.language, body.code))
        return {"revision": body.revision + 1}


def _preferences(db, account_id):
    return db.execute("SELECT revision,settings FROM preferences WHERE account_id=?", (account_id,)).fetchone()


@router.get("/me/practice-settings")
def get_preferences(member: Member):
    with _workspace() as store:
        row = _preferences(store, member.account_id)
        return Preferences(revision=row["revision"], **json.loads(row["settings"])) if row else Preferences(revision=0)


@router.put("/me/practice-settings")
def save_preferences(member: Member, body: Preferences):
    values = body.model_dump(exclude={"revision"})
    with _workspace(write=True) as store:
        row = _preferences(store, member.account_id)
        if row and json.loads(row["settings"]) == values:
            return {"revision": row["revision"]}
        _check_revision(row, body.revision)
        store.execute("""INSERT INTO preferences(account_id,revision,settings) VALUES (?,?,?)
                         ON CONFLICT(account_id) DO UPDATE SET revision=excluded.revision,settings=excluded.settings""",
                      (member.account_id, body.revision + 1, json.dumps(values)))
        return {"revision": body.revision + 1}


# Changes on the list page must not conflict with an open editor's preferences.
def _catalog_settings(store, account_id):
    return store.execute("SELECT revision,page_size FROM catalog_settings WHERE account_id=?", (account_id,)).fetchone()


@router.get("/me/catalog-settings")
def get_catalog_settings(member: Member) -> CatalogSettings:
    with _workspace() as store:
        row = _catalog_settings(store, member.account_id)
        return CatalogSettings(**row) if row else CatalogSettings(revision=0, page_size=50)


@router.put("/me/catalog-settings")
def save_catalog_settings(member: Member, body: CatalogSettings):
    with _workspace(write=True) as store:
        row = _catalog_settings(store, member.account_id)
        if row and row["page_size"] == body.page_size:
            return {"revision": row["revision"]}
        _check_revision(row, body.revision)
        store.execute("""INSERT INTO catalog_settings(account_id,revision,page_size) VALUES (?,?,?)
                         ON CONFLICT(account_id) DO UPDATE SET
                         revision=excluded.revision, page_size=excluded.page_size""",
                      (member.account_id, body.revision + 1, body.page_size))
        return {"revision": body.revision + 1}
