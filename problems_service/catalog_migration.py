"""Current problem policy migration; retired submission receipts stay immutable."""
from copy import deepcopy
import json
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST, ACTIVE_LANGUAGES, canonical_language, migrate_languages, migrate_limit_keys, runtime_profile_id


LEGACY_DEFAULT_LANGUAGES = frozenset(("cpp17", "python311", "java8", "c99", "pypy3", "kotlin"))


def _legacy_defaults(value):
    return (isinstance(value, list) and len(value) == len(LEGACY_DEFAULT_LANGUAGES)
            and all(isinstance(item, str) for item in value)
            and frozenset(value) == LEGACY_DEFAULT_LANGUAGES)


def inherited_contest_default(db, publication, current, spec):
    """Recognize the old import default, never an authored language restriction.

    The first catalog migration stamped imported default-six lists as current.
    Only its unchanged, two-revision import chain qualifies for this repair.
    Explicit subsets, resource overrides and all manager edits remain intact.
    """
    document, judge = spec["document"], spec["judge"]
    if (publication["source_kind"] != "contest" or current["actor"] != "system:catalog"
            or current["number"] != 2 or not _legacy_defaults(document.get("languages"))
            or document.get("catalog_digest") != CATALOG_DIGEST
            or judge.get("language_resource_limits") != {}):
        return False
    imported = document.get("contest_import")
    source = json.loads(current["source"]).get("package_source", {})
    sources = imported.get("sources") if isinstance(imported, dict) else None
    if (not isinstance(sources, list) or not sources
            or any(not isinstance(item, dict) or not _legacy_defaults(item.get("expected_languages")) for item in sources)
            or not isinstance(source, dict) or source.get("catalog_migrated_from") != "legacy-v1"):
        return False
    if db.execute("SELECT 1 FROM problem_revision_audit WHERE problem_id=? LIMIT 1",
                  (publication["id"],)).fetchone():
        return False
    history = db.execute("SELECT number,document,judge_spec FROM problem_revisions WHERE problem_id=? ORDER BY number",
                         (publication["id"],)).fetchall()
    if len(history) != 2 or history[0]["number"] != 1:
        return False
    baseline, baseline_judge = json.loads(history[0]["document"]), json.loads(history[0]["judge_spec"])
    return (_legacy_defaults(baseline.get("languages"))
            and not baseline.get("catalog_id")
            and baseline_judge.get("language_resource_limits") == {})


def normalize_spec(value):
    result = deepcopy(value)
    document, judge = result["document"], result["judge"]
    document["languages"] = migrate_languages(document.get("languages", []))
    judge["language_resource_limits"] = migrate_limit_keys(judge.get("language_resource_limits", {}))
    for key in ("document", "judge"):
        result[key]["catalog_id"], result[key]["catalog_digest"] = CATALOG_ID, CATALOG_DIGEST
    for resource in judge.get("resources", []):
        if resource.get("role") not in {"checker", "interactor"}:
            continue
        language = canonical_language(resource.get("source_language"))
        if not language:
            name = resource.get("name", "")
            language = next((lang for extension,lang in ((".cpp","cpp17"),(".cc","cpp17"),(".cxx","cpp17"),(".c++","cpp17"),(".c","c99"),(".py","python311")) if name.lower().endswith(extension)), None)
        if language not in ACTIVE_LANGUAGES:
            raise ValueError("Checker needs an explicit supported source language")
        resource["source_language"], resource["runtime_profile_id"] = language, runtime_profile_id(language)
    return result


def migrate_publications(db):
    from . import revisions
    rows = db.execute("SELECT * FROM publications WHERE status='approved'").fetchall()
    for publication in rows:
        current = revisions.ensure_current_revision(db, publication["id"])
        original = {"document": json.loads(current["document"]), "judge": json.loads(current["judge_spec"])}
        migrated = normalize_spec(original)
        if inherited_contest_default(db, publication, current, original):
            migrated["document"]["languages"] = list(ACTIVE_LANGUAGES)
            revisions._publish(db, publication, current, title=current["title"],
                document=migrated["document"], judge_spec=migrated["judge"],
                digest=current["digest"], asset_digest=current["asset_digest"],
                actor="system:catalog-defaults", reason="문제집 기본 제출 언어 확장 · " + CATALOG_ID,
                source={"default_languages_expanded_from": original["document"]["languages"]})
            continue
        if migrated == original:
            continue
        revision = revisions._insert(db, publication, number=current["number"] + 1,
            digest=current["digest"], asset_digest=current["asset_digest"], title=current["title"],
            document=migrated["document"], judge_spec=migrated["judge"], actor="system:catalog",
            reason="채점 언어 환경 자동 이관 · " + CATALOG_ID,
            source={"catalog_migrated_from": original["document"].get("catalog_id", "legacy-v1")})
        db.execute("""UPDATE publications SET document=?,judge_spec=?,current_revision_id=?,revision_number=?,revision_created_at=? WHERE id=?""",
            (revisions.canonical(migrated["document"]), revisions.canonical(migrated["judge"]), revision["id"], revision["number"], revision["created_at"], publication["id"]))


def protect_records(db):
    # Quarantine unstarted/ready manual requests; never rewrite parent receipts.
    db.execute("""UPDATE rejudge_items SET status='skipped',finished_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
        WHERE status IN ('waiting','running') AND submission_id IN (SELECT id FROM submissions
        WHERE language_catalog<>? OR language_catalog_digest IS NULL OR language_catalog_digest<>?)""", (CATALOG_ID,CATALOG_DIGEST))
    db.execute("""UPDATE rejudge_requests SET status='completed' WHERE status IN ('queued','running')
        AND NOT EXISTS(SELECT 1 FROM rejudge_items WHERE request_id=rejudge_requests.id AND status IN ('waiting','running'))""")
    db.execute("DROP TRIGGER IF EXISTS legacy_submission_immutable")
    # Catalog constants are generated trusted identifiers, never user strings.
    db.execute(f"""CREATE TRIGGER legacy_submission_immutable BEFORE UPDATE ON submissions
        WHEN COALESCE(OLD.language_catalog,'')<>'{CATALOG_ID}' OR OLD.language_catalog_digest IS NULL OR OLD.language_catalog_digest<>'{CATALOG_DIGEST}'
        BEGIN SELECT RAISE(ABORT,'legacy_submission_immutable'); END""")
