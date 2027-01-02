"""Immutable public problem revisions and transactional management primitives.

Callers own authorization and the transaction/commit. No publication, private
archive, or submission is deleted when the current revision changes.
"""

import hashlib
import json
import re

from fastapi import HTTPException

from . import attribution, source_registry, source_selection
from .db import now


CONTENT_FIELDS = frozenset({"title", "statement", "default_language", "translations"})
LANGUAGE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,99}")
ASSET = re.compile(r"asset://(asset-[0-9]+)")
MAX_DOCUMENT_BYTES = 16 * 1024**2


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def document_digest(document):
    return hashlib.sha256(canonical(document).encode()).hexdigest()


def _source(publication, extra=None):
    return {"kind": publication["source_kind"], "id": publication["source_id"],
            "revision": publication["source_revision"], **({"package_source": extra} if extra else {})}


def _insert(db, publication, *, number, digest, asset_digest, title, document, judge_spec,
            actor, reason, source=None):
    created = now()
    cursor = db.execute(
        """INSERT INTO problem_revisions(problem_id,number,digest,asset_digest,document_digest,title,
               document,judge_spec,actor,reason,source,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (publication["id"], number, digest, asset_digest, document_digest(document), title,
         canonical(document), canonical(judge_spec), actor, reason, canonical(_source(publication, source)), created),
    )
    return dict(db.execute("SELECT * FROM problem_revisions WHERE id=?", (cursor.lastrowid,)).fetchone())


def current_editor_document(publication, revision):
    """Include backfilled Editor tags without changing the immutable judging revision."""
    current = dict(revision)
    if current["document"] != publication["document"]:
        active = json.loads(publication["document"])
        tags = active.get("algorithm_ids")
        doc = json.loads(current["document"])
        if "attribution_id" in active and "attribution_id" not in doc:
            # The one-time projection is present only on the live publication.
            # Historical revisions remain byte-for-byte immutable.
            attribution.preserve(doc, active)
        if isinstance(tags, list) and "algorithm_ids" not in doc:
            doc["algorithm_ids"] = tags
        if "attribution_id" in doc or isinstance(tags, list):
            current["document"] = canonical(doc)
            current["document_digest"] = document_digest(doc)
    return current


def ensure_current_revision(db, problem_id):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    publication = db.execute("SELECT * FROM publications WHERE id=?", (problem_id,)).fetchone()
    if not publication:
        raise HTTPException(404, "문제를 찾을 수 없습니다.")
    if publication["current_revision_id"] is not None:
        revision = db.execute("SELECT * FROM problem_revisions WHERE id=? AND problem_id=?",
                              (publication["current_revision_id"], problem_id)).fetchone()
        if not revision:
            raise ValueError("Invalid current problem revision")
        return current_editor_document(publication, revision)
    revision = _insert(
        db, publication, number=1, digest=publication["digest"], asset_digest=publication["digest"],
        title=publication["title"], document=json.loads(publication["document"]),
        judge_spec=json.loads(publication["judge_spec"]), actor=publication["reviewer_id"] or publication["author_id"],
        reason="기존 문제 버전 보존", source=None,
    )
    db.execute("""UPDATE publications SET current_revision_id=?,revision_number=1,revision_created_at=?
                  WHERE id=? AND current_revision_id IS NULL""", (revision["id"], revision["created_at"], problem_id))
    return revision


def pin_legacy_submissions(db, problem_id, revision_id):
    # Fixtures, old writers, and in-flight batches may still have NULL here.
    # Freeze all of them before a manager changes this problem's current data.
    db.execute("UPDATE submissions SET problem_revision_id=? WHERE problem_id=? AND problem_revision_id IS NULL",
               (revision_id, problem_id))


def _prepare_change(db, problem_id, expected_revision, actor, reason):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
        raise HTTPException(422, "변경한 관리자를 확인해 주세요.")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
        raise HTTPException(422, "변경 사유를 2,000자 이내로 입력해 주세요.")
    publication = db.execute("SELECT * FROM publications WHERE id=? AND status='approved'", (problem_id,)).fetchone()
    if not publication:
        raise HTTPException(404, "공개된 문제를 찾을 수 없습니다.")
    current = ensure_current_revision(db, problem_id)
    if type(expected_revision) is not int or current["number"] != expected_revision:
        raise HTTPException(409, {"code": "problem_revision_conflict", "message": "다른 관리자가 문제를 변경했습니다. 새 버전을 확인해 주세요."})
    pin_legacy_submissions(db, problem_id, current["id"])
    return publication, current


def _publish(db, publication, current, *, title, document, judge_spec, digest, asset_digest, actor, reason, source=None):
    if len(canonical(document).encode()) > MAX_DOCUMENT_BYTES:
        raise HTTPException(413, "문제 지문과 메타데이터는 16 MiB까지 저장할 수 있습니다.")
    if (not (source or {}).get("source_catalog") and title == current["title"] and document == json.loads(current["document"])
            and judge_spec == json.loads(current["judge_spec"]) and digest == current["digest"]
            and asset_digest == current["asset_digest"]):
        return current
    revision = _insert(db, publication, number=current["number"] + 1, digest=digest, asset_digest=asset_digest,
                       title=title, document=document, judge_spec=judge_spec, actor=actor.strip(), reason=reason.strip(), source=source)
    result = db.execute(
        """UPDATE publications SET current_revision_id=?,revision_number=?,revision_created_at=?,
               digest=?,title=?,document=?,judge_spec=? WHERE id=? AND current_revision_id=?""",
        (revision["id"], revision["number"], revision["created_at"], digest, title, revision["document"],
         revision["judge_spec"], publication["id"], current["id"]),
    )
    if result.rowcount != 1:
        raise HTTPException(409, "문제 버전이 변경되었습니다. 다시 확인해 주세요.")
    db.execute("INSERT INTO problem_revision_audit(problem_id,revision_id,previous_revision_id,actor,reason,created_at) VALUES(?,?,?,?,?,?)",
               (publication["id"], revision["id"], current["id"], actor.strip(), reason.strip(), revision["created_at"]))
    return revision


def update_statement(db, problem_id, *, expected_revision, changes, actor, reason):
    if not isinstance(changes, dict) or not changes or not set(changes) <= CONTENT_FIELDS | {"attribution"}:
        raise HTTPException(422, "제목·지문·지문 언어·출처 및 기여자만 변경할 수 있습니다.")
    publication, current = _prepare_change(db, problem_id, expected_revision, actor, reason)
    document = json.loads(current["document"])
    if "title" in changes and (not isinstance(changes["title"], str) or not changes["title"].strip() or len(changes["title"]) > 255):
        raise HTTPException(422, "문제 제목을 255자 이내로 입력해 주세요.")
    if "statement" in changes and (not isinstance(changes["statement"], str) or len(changes["statement"]) > 4 * 1024**2):
        raise HTTPException(422, "문제 지문을 입력해 주세요.")
    if "default_language" in changes and (not isinstance(changes["default_language"], str) or not LANGUAGE.fullmatch(changes["default_language"])):
        raise HTTPException(422, "지문 언어를 확인해 주세요.")
    if "translations" in changes:
        translations = changes["translations"]
        if (not isinstance(translations, dict) or len(translations) > 100
                or any(not isinstance(language, str) or not LANGUAGE.fullmatch(language)
                       or not isinstance(item, dict) or not set(item) <= {"title", "statement"}
                       or any(not isinstance(value, str) for value in item.values())
                       or len(item.get("title", "")) > 255 or len(item.get("statement", "")) > 4 * 1024**2
                       for language, item in translations.items())):
            raise HTTPException(422, "번역 지문을 확인해 주세요.")
    # Save the old sources before replacing any language with its clean editor text.
    identities = {}
    info = source_registry.load(db, document, identities=identities)
    catalog_change = None
    if "attribution" in changes:
        changes = dict(changes)
        value = changes.pop("attribution")
        ref = source_registry.reference(db, document)
        source_id = ref and ref["id"]
        if isinstance(value, dict) and "catalog" in value:
            value = dict(value)
            source_id, catalog_change = source_selection.replace(db, problem_id, ref, value.pop("catalog"))
        info = attribution.validate(value)
        source_registry.save(db, document, info, source_id, identities=identities)
    elif not info["sources"] and not info["credits"] and info["label"] is None:
        document.pop("attribution", None)
    document.update(changes)
    texts = [document.get("statement", ""), *(item.get("statement", "") for item in document.get("translations", {}).values())]
    texts.extend(info["sources"].values())
    if any(asset not in document.get("assets", {}) for text in texts for asset in ASSET.findall(text)):
        raise HTTPException(422, "등록되지 않은 지문 이미지입니다. 새 이미지는 Editor 패키지로 변경해 주세요.")
    title = changes.get("title", current["title"]).strip()
    if "title" in changes:
        document["title"] = title
    return _publish(db, publication, current, title=title, document=document,
                    judge_spec=json.loads(current["judge_spec"]), digest=current["digest"],
                    asset_digest=current["asset_digest"], actor=actor, reason=reason,
                    source={"source_catalog": catalog_change} if catalog_change else None)


def replace_validated_package(db, problem_id, *, expected_revision, validated, digest, actor, reason,
                              source=None, preserve_statement=False):
    # The HTTP/service caller must have obtained `validated` from Core after
    # validating the stored immutable archive, never from a browser JSON body.
    from .publications import archive_path
    if (not isinstance(validated, dict) or not isinstance(validated.get("document"), dict)
            or not isinstance(validated.get("judge"), dict) or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest) or type(preserve_statement) is not bool
            or not archive_path(digest).is_file()):
        raise HTTPException(422, "Core 검증을 마친 문제 패키지가 필요합니다.")
    publication, current = _prepare_change(db, problem_id, expected_revision, actor, reason)
    document = dict(validated["document"])
    previous = json.loads(current["document"])
    attribution.preserve(document, previous)
    old_tags = previous.get("algorithm_ids")
    if old_tags and (preserve_statement or not document.get("algorithm_ids")):
        document["algorithm_ids"] = old_tags
    asset_digest = digest
    if preserve_statement:
        for key in CONTENT_FIELDS | {"assets"}:
            if key in previous:
                document[key] = previous[key]
            else:
                document.pop(key, None)
        asset_digest = current["asset_digest"]
    title = document.get("title")
    if not isinstance(title, str) or not title.strip():
        raise HTTPException(422, "패키지의 문제 제목을 확인해 주세요.")
    return _publish(db, publication, current, title=title, document=document, judge_spec=validated["judge"],
                    digest=digest, asset_digest=asset_digest, actor=actor, reason=reason, source=source)
