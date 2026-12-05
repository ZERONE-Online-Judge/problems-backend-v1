from copy import deepcopy
from io import BytesIO
import json
from uuid import uuid4
import zipfile

from fastapi.testclient import TestClient
import pytest

from problems_service import judge_batches, publications, revisions, submissions
from problems_service.auth import ProblemsUser
from problems_service.catalog_migration import LEGACY_DEFAULT_LANGUAGES, normalize_spec
from problems_service.db import connect, init_db, now
from problems_service.judge_catalog import ACTIVE_LANGUAGES, CATALOG_DIGEST, CATALOG_ID
from problems_service.main import app
from test_revisions import problem


@pytest.fixture
def imported_default(problem):
    """The actual legacy import -> automatic catalog migration history shape."""
    _, validated, _ = problem
    document, judge = deepcopy(validated["document"]), deepcopy(validated["judge"])
    document["languages"] = sorted(LEGACY_DEFAULT_LANGUAGES)
    document["contest_import"] = {"contest_id": "source-contest", "sources": [
        {"id": "original-problem", "expected_languages": list(document["languages"])}]}
    with connect() as db:
        db.execute("UPDATE publications SET document=?,judge_spec=? WHERE id=1",
                   (revisions.canonical(document), revisions.canonical(judge)))
        first = revisions.ensure_current_revision(db, 1)
        publication = db.execute("SELECT * FROM publications WHERE id=1").fetchone()
        migrated = normalize_spec({"document": document, "judge": judge})
        second = revisions._insert(db, publication, number=2, digest=first["digest"],
            asset_digest=first["asset_digest"], title=first["title"],
            document=migrated["document"], judge_spec=migrated["judge"], actor="system:catalog",
            reason="채점 언어 환경 자동 이관 · " + CATALOG_ID,
            source={"catalog_migrated_from": "legacy-v1"})
        db.execute("UPDATE publications SET document=?,judge_spec=?,current_revision_id=?,revision_number=2,revision_created_at=? WHERE id=1",
                   (second["document"], second["judge_spec"], second["id"], second["created_at"]))
        db.execute("""INSERT INTO submissions(id,problem_id,account_id,language,source_code,status,
            created_at,updated_at,problem_revision_id,language_catalog,language_catalog_digest)
            VALUES('legacy-default',1,'old-account','cpp17','old-source','accepted',?,?,?,'legacy-v1',NULL)""",
                   (now(), now(), first["id"]))
        old = dict(db.execute("SELECT * FROM submissions WHERE id='legacy-default'").fetchone())
    return first, second, old


def test_imported_full_default_expands_public_api_and_keeps_history_immutable(imported_default):
    first, second, old = imported_default
    init_db()
    init_db()
    with connect() as db:
        current = revisions.ensure_current_revision(db, 1)
        assert current["number"] == 3
        assert json.loads(current["document"])["languages"] == list(ACTIVE_LANGUAGES)
        before_document = json.loads(second["document"])
        before_document["languages"] = list(ACTIVE_LANGUAGES)
        assert json.loads(current["document"]) == before_document
        assert current["judge_spec"] == second["judge_spec"]
        for original in (first, second):
            assert dict(db.execute("SELECT * FROM problem_revisions WHERE id=?", (original["id"],)).fetchone()) == original
        assert dict(db.execute("SELECT * FROM submissions WHERE id='legacy-default'").fetchone()) == old
        assert db.execute("SELECT count(*) FROM problem_revisions").fetchone()[0] == 3
        audit = dict(db.execute("SELECT * FROM problem_revision_audit").fetchone())
        assert audit["actor"] == "system:catalog-defaults"
        assert audit["previous_revision_id"] == second["id"]
    response = TestClient(app).get("/api/problems/1")
    assert response.status_code == 200
    assert response.json()["languages"] == list(ACTIVE_LANGUAGES)


@pytest.mark.parametrize("language", ACTIVE_LANGUAGES)
def test_newly_enabled_language_reaches_submission_and_pinned_snapshot(imported_default, language):
    init_db()
    with connect() as db:
        result = submissions.submit(1, submissions.Source(language=language, source_code="synthetic source"), db,
            ProblemsUser(account_id=str(uuid4()), handle="member"))
        job = dict(db.execute("""SELECT s.*,r.digest,r.document,r.judge_spec,r.number AS problem_revision
            FROM submissions AS s JOIN problem_revisions AS r ON r.id=s.problem_revision_id WHERE s.id=?""",
            (result["id"],)).fetchone())
        assert job["problem_revision"] == 3 and job["language"] == language
        spec = json.loads(job["judge_spec"])
        with BytesIO() as target:
            judge_batches.write_snapshot(target, job, spec)
            target.seek(0)
            manifest = json.loads(zipfile.ZipFile(target).read("manifest.json"))
        assert manifest["source"]["language"] == language
        assert manifest["runtime_profile_id"] == CATALOG_ID + ":" + language
        assert manifest["catalog_digest"] == CATALOG_DIGEST


@pytest.mark.parametrize("restriction", ["editor-source", "authored-revision", "audit", "subset",
    "import-subset", "custom-limits", "unknown-origin", "later-revision"])
def test_manual_or_ambiguous_restrictions_are_not_widened(imported_default, restriction):
    with connect() as db:
        publication = dict(db.execute("SELECT * FROM publications WHERE id=1").fetchone())
        current = revisions.ensure_current_revision(db, 1)
        document, judge = json.loads(current["document"]), json.loads(current["judge_spec"])
        if restriction == "editor-source":
            db.execute("UPDATE publications SET source_kind='editor' WHERE id=1")
        elif restriction == "authored-revision":
            current = {**current, "actor": "manager"}
        elif restriction == "audit":
            db.execute("INSERT INTO problem_revision_audit(problem_id,revision_id,previous_revision_id,actor,reason,created_at) VALUES(1,?,?, 'manager','Explicit languages',?)",
                       (current["id"], imported_default[0]["id"], now()))
        elif restriction == "subset":
            document["languages"] = ["cpp17"]
        elif restriction == "import-subset":
            document["contest_import"]["sources"][0]["expected_languages"] = ["cpp17"]
        elif restriction == "custom-limits":
            judge["language_resource_limits"] = {"cpp17": {"time_limit_ms": 777}}
        elif restriction == "unknown-origin":
            current = {**current, "source": '{}'}
        else:
            current = {**current, "number": 3}
        # Immutable revision guards stay active: emulate an alternate valid
        # history at the predicate boundary, never rewrite historical rows.
        from problems_service.catalog_migration import inherited_contest_default
        publication = dict(db.execute("SELECT * FROM publications WHERE id=1").fetchone())
        assert not inherited_contest_default(db, publication, current, {"document": document, "judge": judge})
