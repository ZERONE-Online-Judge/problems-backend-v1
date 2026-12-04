"""Current problem policy migration; retired submission receipts stay immutable."""
from copy import deepcopy
import json
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST, ACTIVE_LANGUAGES, canonical_language, migrate_languages, migrate_limit_keys, runtime_profile_id


def normalize_spec(value):
    result = deepcopy(value)
    document, judge = result["document"], result["judge"]
    document["languages"] = migrate_languages(document.get("languages", []))
    judge["language_resource_limits"] = migrate_limit_keys(judge.get("language_resource_limits", {}))
    for key in ("document", "judge"):
        result[key]["catalog_id"], result[key]["catalog_digest"] = CATALOG_ID, CATALOG_DIGEST
    for resource in judge.get("resources", []):
        if resource.get("role") != "checker":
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
