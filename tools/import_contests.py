"""Explicit maintenance-only import of the two authorized 2026 contest libraries."""

import argparse
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, NAMESPACE_URL, uuid4, uuid5
import zipfile

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError, model_validator

from problems_service import attribution, core_judge, publications, source_catalog, source_registry, sso, workbooks
from problems_service.auth import ProblemsUser
from problems_service.config import settings
from problems_service.db import connect, now
from problems_service.judge_catalog import LEGACY_LANGUAGES

AUTHORIZED = {
    "33c0009c-9219-4bb8-93ad-0b7dd092fe70": "2026 HEPC",
    "755cab93-4cab-4926-9f71-09a237bde73f": "2026 ZOAC",
}
AUDIT_SCHEMA = """CREATE TABLE IF NOT EXISTS contest_import_audit (
    plan_sha256 TEXT PRIMARY KEY, manifest_sha256 TEXT NOT NULL,
    actor_account_id TEXT NOT NULL, applied_at TEXT NOT NULL, result_json TEXT NOT NULL
)"""


class AtomicReview:
    """Reuse normal review logic while the maintenance batch owns the commit."""
    def __init__(self, db):
        self.db = db

    def __getattr__(self, name):
        return getattr(self.db, name)

    def commit(self):
        pass


class ImportFailure(ValueError):
    pass


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceProblem(Strict):
    id: UUID
    code: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_. -]+$")
    title: str = Field(min_length=1, max_length=255)
    order: StrictInt = Field(ge=1)
    source_revision: StrictInt = Field(ge=0, le=2**31 - 1)
    package_path: Path
    package_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_url: str
    expected_languages: list[str] = Field(min_length=1, max_length=len(LEGACY_LANGUAGES))
    expected_score_mode: str = Field(pattern=r"^(icpc|ioi)$")
    expected_testcases: StrictInt = Field(ge=1, le=1000)
    division_id: UUID | None = None
    division_name: str | None = Field(default=None, max_length=120)
    alias_of: UUID | None = None


class Collection(Strict):
    key: str = Field(pattern=r"^[a-z0-9_-]{1,40}$")
    title: str = Field(min_length=1, max_length=120)
    source_ids: list[UUID] = Field(min_length=1, max_length=200)


class SourceContest(Strict):
    id: UUID
    title: str
    ended_at: AwareDatetime
    is_public: StrictBool
    source_url: str
    expected_problem_count: StrictInt = Field(ge=1, le=200)
    problems: list[SourceProblem] = Field(min_length=1, max_length=200)
    workbooks: list[Collection] | None = Field(default=None, min_length=1, max_length=20)

    @model_validator(mode="after")
    def check_source(self):
        contest_id = str(self.id)
        if AUTHORIZED.get(contest_id) != self.title:
            raise ValueError("Only the explicitly authorized HEPC and ZOAC contests can be imported")
        if not self.is_public or self.ended_at > datetime.now(timezone.utc):
            raise ValueError("The contest must be public and already ended")
        if len(self.problems) != self.expected_problem_count:
            raise ValueError("The source problem count differs from the manifest")
        ids = {str(item.id) for item in self.problems}
        if len(ids) != len(self.problems) or [item.order for item in self.problems] != list(range(1, len(self.problems) + 1)):
            raise ValueError("Source IDs must be unique and problems must retain their explicit consecutive order")
        for item in [self, *self.problems]:
            url = urlsplit(item.source_url)
            prefix = "/contests/" + contest_id
            if (url.scheme != "https" or url.netloc != "contest.zoj.kr" or url.fragment
                    or not (url.path == prefix or url.path.startswith(prefix + "/"))):
                raise ValueError("Source links must point to this contest on contest.zoj.kr")
            if url.query:
                query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
                if (not isinstance(item, SourceProblem) or item.division_id is None or set(query) != {"divisionId"}
                        or len(query["divisionId"]) != 1 or UUID(query["divisionId"][0]) != item.division_id):
                    raise ValueError("Only the source problem's explicit divisionId query is allowed")
        sources = {item.id: item for item in self.problems}
        for item in self.problems:
            if item.alias_of and (item.alias_of not in sources or item.alias_of == item.id or sources[item.alias_of].alias_of):
                raise ValueError("Aliases must name a primary source problem in the same contest")
        if self.workbooks:
            if len({item.key for item in self.workbooks}) != len(self.workbooks):
                raise ValueError("Collection keys must be unique")
            covered = set()
            for workbook in self.workbooks:
                if len(set(workbook.source_ids)) != len(workbook.source_ids) or not set(workbook.source_ids) <= set(sources):
                    raise ValueError("Each collection must reference unique manifest source IDs")
                covered.update(workbook.source_ids)
            if covered != set(sources):
                raise ValueError("Every source problem must appear in a contest collection")
        return self


class Manifest(Strict):
    format: str = Field(pattern=r"^zoj-contest-import-v1$")
    operator_account_id: UUID
    contests: list[SourceContest] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def exact_scope(self):
        if {str(item.id) for item in self.contests} != set(AUTHORIZED):
            raise ValueError("The manifest must contain exactly the authorized HEPC and ZOAC IDs")
        return self


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ImportFailure("Duplicate JSON fields are not allowed")
        result[key] = value
    return result


def load_manifest(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ImportFailure("A regular manifest smaller than 1MiB is required")
    raw = path.read_text(encoding="utf-8")
    try:
        manifest = Manifest.model_validate(json.loads(raw, object_pairs_hook=unique_json))
    except ValidationError as error:
        fields = ", ".join(".".join(map(str, issue["loc"])) for issue in error.errors())
        raise ImportFailure("Manifest validation failed at: " + fields) from None
    return manifest, hashlib.sha256(raw.encode()).hexdigest()


def canonical_archive(path):
    # Core has already verified each file's byte count, SHA256 and exact ZIP membership.
    # The canonical manifest includes those content hashes but excludes ZIP timestamps,
    # entry order and compression choices. Problem settings and source metadata remain strict.
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"), object_pairs_hook=unique_json)
    return hashlib.sha256(encoded(manifest).encode()).hexdigest()


def citation(statement, sources, contest):
    match = publications.META.match(statement)
    metadata, body = {}, statement
    if match:
        try:
            metadata = json.loads(match[1], object_pairs_hook=unique_json)
        except ValueError:
            raise ImportFailure("Existing statement metadata cannot be preserved") from None
        if not isinstance(metadata, dict):
            raise ImportFailure("Existing statement metadata must be an object")
        body = statement[match.end():]
    note = metadata.get("note", "")
    if not isinstance(note, str):
        raise ImportFailure("Existing statement note must be text")
    links = []
    for source in sources:
        label = contest.title + (" · " + source.division_name if source.division_name else "") + " · " + source.code + "번 문제"
        links.append("[" + label.replace("[", "\\[").replace("]", "\\]") + "](" + source.source_url + ")")
    metadata["note"] = note.rstrip() + ("\n\n" if note.strip() else "") + "출처: " + " · ".join(links)
    return "<!--ZOJ_META:" + encoded(metadata) + "-->\n" + body


def source_identity(contest, problem):
    return str(contest.id) + "/" + str(problem.id)


def collection_id(contest, collection):
    return uuid5(NAMESPACE_URL, "zoj-contest-library:" + str(contest.id) + ":" + collection.key).hex


@contextmanager
def prepare_import(path):
    manifest, manifest_sha = load_manifest(path)
    if not core_judge.enabled() or not sso.enabled():
        raise ImportFailure("The shared SSO and Core Judge must be configured")
    try:
        actor = sso.call("accounts/" + str(manifest.operator_account_id), None)
    except HTTPException:
        raise ImportFailure("The operator account could not be verified with Core SSO") from None
    if (actor.get("account_id") != str(manifest.operator_account_id) or actor.get("is_service_master") is not True
            or actor.get("suspended") is not False or not actor.get("handle")):
        raise ImportFailure("A registered, active canonical service master is required")
    if not (settings.data_dir / "problems.sqlite3").is_file():
        raise ImportFailure("An initialized Problems database is required")
    with tempfile.TemporaryDirectory(prefix="zoj-contest-import-") as directory:
        prepared = {}
        for contest in manifest.contests:
            for problem in contest.problems:
                source = problem.package_path
                if not source.is_absolute() or source.is_symlink() or not source.is_file() or source.stat().st_size > publications.MAX_PACKAGE:
                    raise ImportFailure("Each source must be a regular private ZIP of at most 2GiB")
                frozen = Path(directory) / (str(problem.id) + ".zip")
                shutil.copyfile(source, frozen)
                frozen.chmod(0o600)
                checksum = digest(frozen)
                if checksum != problem.package_sha256:
                    raise ImportFailure("A package SHA256 differs from the explicit manifest")
                try:
                    with frozen.open("rb") as file:
                        spec = core_judge.validate_package(file)
                except HTTPException:
                    raise ImportFailure("Core package validation failed for " + contest.title + " " + problem.code) from None
                document, judge = spec["document"], spec["judge"]
                if (document.get("title") != problem.title or set(document.get("languages", [])) != set(problem.expected_languages)
                        or len(judge.get("testcases", [])) != problem.expected_testcases
                        or ("ioi" if judge.get("subtasks") else "icpc") != problem.expected_score_mode):
                    raise ImportFailure("Validated title, final languages, score mode or case count differs from source metadata")
                prepared[str(problem.id)] = dict(source=problem, contest=contest, path=frozen,
                    sha256=checksum, canonical=canonical_archive(frozen), spec=spec)
        groups = []
        for contest in manifest.contests:
            for problem in contest.problems:
                if problem.alias_of:
                    if prepared[str(problem.id)]["canonical"] != prepared[str(problem.alias_of)]["canonical"]:
                        raise ImportFailure("An alias differs from its primary package content or settings")
                    continue
                group = prepared[str(problem.id)]
                group["sources"] = [item for item in contest.problems if item.id == problem.id or item.alias_of == problem.id]
                document = deepcopy(group["spec"]["document"])
                document["statement"] = citation(document["statement"], group["sources"], contest)
                for translation in document.get("translations", {}).values():
                    translation["statement"] = citation(translation["statement"], group["sources"], contest)
                attribution.separate(document)
                document["contest_import"] = {
                    "contest_id": str(contest.id), "contest_title": contest.title,
                    "package_canonical_sha256": group["canonical"],
                    "source_ids": sorted(str(item.id) for item in group["sources"]),
                    "sources": [item.model_dump(mode="json", exclude={"package_path"}) for item in group["sources"]],
                }
                group["document"] = document
                groups.append(group)
        collections = []
        for contest in manifest.contests:
            for collection in contest.workbooks or [Collection(key="all", title=contest.title, source_ids=[item.id for item in contest.problems])]:
                collections.append(dict(contest=contest, source=collection, id=collection_id(contest, collection),
                    description=contest.title + " 대회 문제를 원래 순서로 모았습니다.\n출처: " + contest.source_url))
        plan_sha = hashlib.sha256(encoded({"manifest": manifest.model_dump(mode="json"),
            "canonical": {key: value["canonical"] for key, value in prepared.items()}}).encode()).hexdigest()
        plan = dict(manifest=manifest, manifest_sha256=manifest_sha, plan_sha256=plan_sha,
                    actor=actor, groups=groups, collections=collections)
        with connect() as db:
            inspect_existing(db, plan)
        yield plan


def inspect_existing(db, plan):
    mapped = {}
    for group in plan["groups"]:
        identities = [source_identity(group["contest"], source) for source in group["sources"]]
        rows = db.execute("SELECT * FROM publications WHERE source_kind='contest' AND source_id IN (" +
                          ",".join("?" for _ in identities) + ")", identities).fetchall()
        if len(rows) > 1:
            raise ImportFailure("More than one existing public number claims a source identity")
        existing = rows[0] if rows else None
        if existing:
            stored_document = json.loads(existing["document"])
            metadata = stored_document.get("contest_import", {})
            if (existing["status"] != "approved" or existing["author_id"] != plan["actor"]["account_id"]
                    or metadata.get("package_canonical_sha256") != group["canonical"]
                    or metadata.get("source_ids") != sorted(str(item.id) for item in group["sources"])):
                raise ImportFailure("An existing source has different content, provenance, ownership or review status")
            def stable_document(value):
                value = deepcopy(value)
                # Compare the same projection for imports predating the source field.
                value["attribution"] = source_registry.load(db, value)
                value.pop("attribution_id", None)
                for item in value.get("contest_import", {}).get("sources", []):
                    item.pop("package_sha256", None)
                return value
            stored_package = publications.archive_path(existing["digest"])
            if (stable_document(stored_document) != stable_document(group["document"])
                    or json.loads(existing["judge_spec"]) != group["spec"]["judge"]
                    or existing["title"] != group["spec"]["document"]["title"]
                    or existing["author_name"] != group["contest"].title
                    or not stored_package.is_file() or digest(stored_package) != existing["digest"]):
                raise ImportFailure("An existing source's public metadata, judge settings or private archive changed")
        group["existing_id"] = existing["id"] if existing else None
        for source in group["sources"]:
            mapped[str(source.id)] = group["existing_id"]
    for collection in plan["collections"]:
        row = db.execute("SELECT * FROM workbooks WHERE id=?", (collection["id"],)).fetchone()
        desired = list(dict.fromkeys(mapped[str(source_id)] for source_id in collection["source"].source_ids))
        if row:
            actual = [item[0] for item in db.execute("SELECT problem_id FROM workbook_problems WHERE workbook_id=? ORDER BY position", (row["id"],))]
            if (row["author_account_id"] != plan["actor"]["account_id"] or row["title"] != collection["source"].title
                    or row["description"] != collection["description"] or row["visibility"] != "public"
                    or row["group_id"] is not None or None in desired or actual != desired):
                raise ImportFailure("An existing collection differs from the explicit import plan")
        collection["exists"] = row is not None
    return mapped


def summary(plan, *, applied=False, backup=None):
    return {"applied": applied, "plan_sha256": plan["plan_sha256"], "manifest_sha256": plan["manifest_sha256"],
        "backup": str(backup) if backup else None,
        "contests": [{"source_contest_id": str(contest.id), "title": contest.title,
            "workbooks": [{"workbook_id": item["id"], "title": item["source"].title, "action": "create" if item.get("created") or not item["exists"] else "skip"}
                          for item in plan["collections"] if item["contest"].id == contest.id],
            "problems": [{"source_problem_id": str(source.id), "problem_id": str(group["existing_id"]) if group["existing_id"] else None,
                          "code": source.code, "action": "create" if group.get("created") or not group["existing_id"] else "skip"}
                         for group in plan["groups"] if group["contest"].id == contest.id for source in group["sources"]]}
            for contest in plan["manifest"].contests]}


def backup_database():
    directory = settings.data_dir / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    target = directory / ("before-contest-import-" + uuid4().hex + ".sqlite3")
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    with connect() as source, closing(sqlite3.connect(target)) as destination:
        source.backup(destination)
    return target


def apply_import(plan, expected_plan):
    if expected_plan != plan["plan_sha256"]:
        raise ImportFailure("The explicit dry-run plan SHA256 does not match")
    with connect() as db:
        inspect_existing(db, plan)
    if all(item["existing_id"] for item in plan["groups"]) and all(item["exists"] for item in plan["collections"]):
        return summary(plan, applied=True)
    backup = backup_database()
    # Stage content-addressed private archives before the SQL transaction. On a
    # failure only unreferenced private blobs may remain; no existing blob is overwritten.
    for group in plan["groups"]:
        if group["existing_id"]:
            continue
        destination = publications.archive_path(group["sha256"])
        if destination.exists():
            if digest(destination) != group["sha256"]:
                raise ImportFailure("An existing content-addressed package is corrupt")
        else:
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix="contest-", delete=False) as staged:
                temporary = Path(staged.name)
                with group["path"].open("rb") as source:
                    shutil.copyfileobj(source, staged)
                staged.flush()
                os.fsync(staged.fileno())
            try:
                try:
                    os.link(temporary, destination)
                except FileExistsError:
                    if digest(destination) != group["sha256"]:
                        raise ImportFailure("A package changed during staging")
            finally:
                temporary.unlink(missing_ok=True)
        directory_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    reviewer = ProblemsUser(account_id=plan["actor"]["account_id"], handle=plan["actor"]["handle"], is_service_master=True)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        mapped = inspect_existing(db, plan)
        db.execute(AUDIT_SCHEMA)
        for group in plan["groups"]:
            if group["existing_id"]:
                continue
            source, contest = group["source"], group["contest"]
            document = deepcopy(group["document"])
            source_registry.migrate_one(db, {"source_kind": "contest"}, document, contest.title)
            result = db.execute("""INSERT INTO publications(source_kind,source_id,source_revision,digest,
                author_id,author_name,title,document,judge_spec,requested_at) VALUES ('contest',?,?,?,?,?,?,?,?,?)""",
                (source_identity(contest, source), source.source_revision, group["sha256"], reviewer.account_id,
                 contest.title, group["spec"]["document"]["title"], encoded(document), encoded(group["spec"]["judge"]), now()))
            problem_id = result.lastrowid
            source_catalog.add_contest(db, problem_id, document)
            publications.review_decision(problem_id, publications.Decision(decision="approve",
                note="사용자가 승인한 대회 문제 이전 · " + contest.title + " · 계획 " + plan["plan_sha256"]), AtomicReview(db), reviewer)
            group["existing_id"] = problem_id
            group["created"] = True
            for alias in group["sources"]:
                mapped[str(alias.id)] = problem_id
        for collection in plan["collections"]:
            if collection["exists"]:
                continue
            date = now()
            db.execute("""INSERT INTO workbooks(id,author_account_id,author_handle,title,description,visibility,created_at,updated_at)
                VALUES (?,?,?,?,?,'public',?,?)""", (collection["id"], reviewer.account_id, reviewer.handle,
                collection["source"].title, collection["description"], date, date))
            ids = list(dict.fromkeys(str(mapped[str(source_id)]) for source_id in collection["source"].source_ids))
            workbooks._replace_problems(db, collection["id"], ids)
            collection["exists"] = True
            collection["created"] = True
        result = summary(plan, applied=True, backup=backup)
        db.execute("INSERT INTO contest_import_audit VALUES (?,?,?,?,?)", (plan["plan_sha256"],
            plan["manifest_sha256"], reviewer.account_id, now(), encoded(result)))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Apply the exact validated dry-run plan.")
    parser.add_argument("--expect-plan-sha256")
    options = parser.parse_args()
    if options.apply and not re.fullmatch(r"[a-f0-9]{64}", options.expect_plan_sha256 or ""):
        parser.error("--apply requires the explicit --expect-plan-sha256 from a dry run")
    try:
        with prepare_import(options.manifest) as plan:
            result = apply_import(plan, options.expect_plan_sha256) if options.apply else summary(plan)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ImportFailure, OSError, ValueError, KeyError) as error:
        parser.exit(1, "Contest import stopped: " + str(error) + "\n")


if __name__ == "__main__":
    main()
