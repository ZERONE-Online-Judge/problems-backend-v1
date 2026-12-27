"""Spoiler-safe catalog tags, keyed by origin so title changes keep their tags."""

import json
import logging
import re
import unicodedata
import zipfile
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException

from . import solved_metadata
from .config import settings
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


@lru_cache(maxsize=2)
def _load(path: Path, version: int) -> dict[str, frozenset[str]]:
    try:
        data = json.loads(path.read_bytes())
        if isinstance(data, dict):
            return {
                key: frozenset(tag for tag in tags if isinstance(tag, str) and tag in LABELS)
                for key, tags in data.items() if isinstance(tags, list)
            }
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("Could not load catalog algorithms")
    return {}


def _index():
    path = settings.data_dir / "catalog-algorithms.json"
    try:
        return _load(path, path.stat().st_mtime_ns)
    except OSError:
        return {}


def for_problem(row, document):
    if document.get("algorithm_ids"):
        return display(document["algorithm_ids"])
    tags = _index().get(f"{row['source_kind']}:{row['source_id']}", ())
    return display(key for key in LABELS if key in tags)


def partner_tags(numbers=None):
    return {pid: tags for pid, _, tags in solved_metadata.rows(numbers) if tags}


def apply_partner_tags(value, pid):
    tags = partner_tags([pid]).get(pid)
    if tags:
        value["algorithms"] = display(canonical_ids(tags))
        value["solved_tags"] = [tag for tag in tags if normalize(tag) not in LOOKUP]


def predicate(algorithm: str, match: str):
    if not algorithm:
        return "", ()
    tags = set(algorithm.split(","))
    if not tags <= LABELS.keys():
        raise HTTPException(422, "알고리즘 분류를 확인해 주세요.")
    sources = [
        origin for origin, labels in _index().items()
        if (tags <= labels if match == "all" else not tags.isdisjoint(labels))
    ]
    # The release catalog predates author-supplied tags. An approved selection
    # overrides that fallback, including on an updated Contest publication.
    sql = """
        AND CASE WHEN json_type(p.document, '$.algorithm_ids') = 'array' THEN
          (SELECT count(*) FROM json_each(p.document, '$.algorithm_ids') tag
            WHERE tag.value IN (SELECT value FROM json_each(?))) >= ?
        ELSE
          (p.source_kind || ':' || p.source_id) IN (SELECT value FROM json_each(?))
        END"""
    params = (json.dumps(sorted(tags)), len(tags) if match == "all" else 1, json.dumps(sources))
    remote = partner_tags()
    if not remote:
        return sql, params
    found = [pid for pid, raw in remote.items() if (
        tags.issubset(canonical_ids(raw)) if match == "all" else not tags.isdisjoint(canonical_ids(raw)))]
    return (f""" AND (p.id IN (SELECT value FROM json_each(?)) OR
                   (p.id NOT IN (SELECT value FROM json_each(?)) {sql}))""",
            (json.dumps(found), json.dumps(list(remote)), *params))


def approved_tags(db):
    """Use the same author override (including an empty array) as predicate()."""
    fallback = _index()
    remote = partner_tags()
    rows = db.execute("""
        SELECT id, source_kind, source_id,
               CASE WHEN json_type(document, '$.algorithm_ids') = 'array'
                    THEN json_extract(document, '$.algorithm_ids') END
        FROM publications WHERE status='approved'
    """)
    for pid, kind, source, tags in rows:
        labels = json.loads(tags) if tags is not None else fallback.get(f"{kind}:{source}", ())
        if pid in remote:
            labels = canonical_ids(remote[pid])
        yield pid, (key for key in labels if isinstance(key, str))
