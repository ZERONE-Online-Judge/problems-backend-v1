"""Read legacy source labels for the one-time Problems registry migration."""

import json
import logging
from functools import lru_cache
from pathlib import Path

from .config import settings


@lru_cache(maxsize=2)
def _editor_sources(path: Path, version: int) -> dict[str, str]:
    try:
        sources = json.loads(path.read_bytes())
        if isinstance(sources, dict):
            return sources
    except (OSError, ValueError):
        pass
    logging.getLogger(__name__).warning("Could not read catalog sources")
    return {}


def source_label(row, document) -> str | None:
    label = None
    if row["source_kind"] == "contest":
        origin = document.get("contest_import")
        if isinstance(origin, dict):
            label = origin.get("contest_title")
    elif row["source_kind"] == "editor":
        path = settings.data_dir / "catalog-sources.json"
        try:
            version = path.stat().st_mtime_ns
        except OSError:
            return None
        label = _editor_sources(path, version).get(row["source_id"])
    if isinstance(label, str) and label.strip():
        return " ".join(label.split())
    return None
