"""Approved Editor classifications and live solved.ac metadata."""

import json
import re
import unicodedata
import zipfile
from pathlib import Path

from fastapi import HTTPException

from . import solved_metadata
from .package_reader import open_package


def normalize(value: str):
    return re.sub(r"[\s._–—-]+", "", unicodedata.normalize("NFKC", value).casefold())


def _read_catalog():
    labels, lookup, options = {}, {}, []
    group = ""
    for raw in Path(__file__).with_name("algorithms.txt").read_text(encoding="utf8").splitlines():
        if not raw or raw.startswith("#"):
            continue
        if raw.startswith("[") and raw.endswith("]"):
            group = raw[1:-1]
            continue
        key, label, *aliases = raw.split("|")
        if not group or not re.fullmatch("[a-z][a-z0-9_]*", key) or key in labels:
            raise ValueError(f"Invalid algorithm id {key!r}")
        labels[key] = label
        for name in (key, label, *aliases):
            term = normalize(name)
            if not term or lookup.setdefault(term, key) != key:
                raise ValueError(f"Ambiguous algorithm name {name!r}")
        options.append(dict(id=key, label=label, group=group, aliases=aliases))
    return labels, lookup, options


LABELS, LOOKUP, OPTIONS = _read_catalog()


def canonical_ids(tags):
    if not isinstance(tags, list) or len(tags) > 30:
        return []
    ids = {LOOKUP.get(normalize(t)) for t in tags if isinstance(t, str) and len(t) <= 160}
    return [key for key in LABELS if key in ids]


def attach_editor_tags(path, document):
    """Only take known IDs from the verified snapshot. Never publish free-form metadata."""
    document.pop("algorithm_ids", None)
    try:
        with open_package(path) as archive:
            info = archive.getinfo("manifest.json")
            if info.file_size > 8 * 1024**2:
                return
            manifest = json.loads(archive.read(info))
            assets = [a for a in manifest.get("assets", []) if a.get("original_filename") == "editor-project.json"
                      and a.get("category") == "package-files/package-resource"]
            if len(assets) != 1:
                return
            info = archive.getinfo(assets[0]["file"])
            if info.file_size > 128 * 1024**2:
                raise HTTPException(413, "에디터 원본이 개별 파일 제한을 초과했습니다.")
            snapshot = json.loads(archive.read(info))
            if snapshot.get("format") != "zoj-editor-source-v1" or snapshot.get("verified") is not True:
                return
            ids = canonical_ids(snapshot["document"]["info"].get("tags"))
            if ids:
                document["algorithm_ids"] = ids
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError, zipfile.BadZipFile):
        # Earlier packages may have no structured Editor snapshot.
        return


def display(ids):
    return [{"id": key, "label": LABELS[key]} for key in ids if key in LABELS]


def local_ids(tags):
    if not isinstance(tags, list):
        return ()
    return tuple(dict.fromkeys(key for key in tags if isinstance(key, str) and key in LABELS))


def for_problem(row, document):
    return display(local_ids(document.get("algorithm_ids")))


def editor_algorithm_ids(row):
    # Partner classifications are dynamic. Only the approved Editor selection
    # may become a default when opening a new copy or resuming an old one.
    return list(local_ids(json.loads(row["document"]).get("algorithm_ids")))


def partner_tags(numbers=None):
    return {row.number: row.tags for row in solved_metadata.rows(numbers) if row.tags}


def _merge(local, remote):
    """Preserve ZOJ order and append each distinct solved.ac classification once."""
    ids = dict.fromkeys(local)
    extra = {}
    for raw in remote:
        term = normalize(raw)
        if term in LOOKUP:
            ids[LOOKUP[term]] = None
        elif term:
            # A new, unrecognized feed key stays visible until the catalog is updated.
            extra.setdefault(term, raw.strip())
    return tuple(ids), list(extra.values())


def apply_partner_metadata(value, pid):
    rows = solved_metadata.rows([pid])
    if not rows:
        return
    partner = rows[0]
    value["solved_ac_problem_id"] = partner.remote_number
    if partner.tags:
        local = (item["id"] for item in value.get("algorithms", ()))
        ids, value["solved_tags"] = _merge(local, partner.tags)
        value["algorithms"] = display(ids)


def predicate(db, algorithm: str, match: str, topic_tags=(), exclude=""):
    if not algorithm and not topic_tags and not exclude:
        return "", ()
    tags = set(algorithm.split(",")) if algorithm else set()
    omitted = set(exclude.split(",")) if exclude else set()
    if not (tags | omitted) <= LABELS.keys() or tags & omitted:
        raise HTTPException(422, "알고리즘 분류를 확인해 주세요.")

    # One scan for both filters, even when an all-match spans the two sources.
    topic = set(topic_tags)
    found = []
    for pid, labels in approved_tags(db):
        if not omitted.isdisjoint(labels) or (topic and topic.isdisjoint(labels)):
            continue
        if not tags or (tags.issubset(labels) if match == "all" else not tags.isdisjoint(labels)):
            found.append(pid)
    return " AND p.id IN (SELECT value FROM json_each(?))", (json.dumps(found),)


def approved_tags(db):
    """The public catalog and topic counts use the same tags as problem details."""
    remote = partner_tags()
    rows = db.execute("""
        SELECT id,
               CASE WHEN json_type(document, '$.algorithm_ids') = 'array'
                    THEN json_extract(document, '$.algorithm_ids') END
        FROM publications WHERE status='approved'
    """)
    for pid, tags in rows:
        local = local_ids(json.loads(tags)) if tags is not None else ()
        yield pid, _merge(local, remote[pid])[0] if pid in remote else local
