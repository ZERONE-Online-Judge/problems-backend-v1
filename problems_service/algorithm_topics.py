"""Curated practice topics. Keep each topic tied to the existing catalog filters."""
from collections import Counter, defaultdict
from pathlib import Path

from fastapi import HTTPException

from . import catalog_algorithms


def _read_topics():
    tags = {item["id"]: item for item in catalog_algorithms.OPTIONS}
    topics = {}
    by_tag = defaultdict(set)
    section = ""
    for line in Path(__file__).with_suffix(".txt").read_text(encoding="utf8").splitlines():
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        key, title, description, ids = line.split("|")
        labels = ids.split()
        if not section or key in topics or not labels or not set(labels) <= tags.keys():
            raise ValueError(f"Invalid algorithm topic: {key}")
        keywords = []
        for label in labels:
            by_tag[label].add(key)
            tag = tags[label]
            keywords.extend([label, tag["label"], *tag["aliases"]])
        topics[key] = {
            "id": key, "section": section, "title": title, "description": description,
            "keywords": list(dict.fromkeys(keywords)), "tags": labels,
        }
    return topics, by_tag


TOPICS, BY_TAG = _read_topics()


def get(key):
    if key not in TOPICS:
        raise HTTPException(422, "알고리즘 주제를 확인해 주세요.")
    return TOPICS[key]


def summary(db, solved):
    counts, completed = Counter(), Counter()
    # A single scan covers every topic. Several matching tags count only once.
    for pid, labels in catalog_algorithms.approved_tags(db):
        keys = {key for label in labels for key in BY_TAG.get(label, ())}
        counts.update(keys)
        if solved is not None and pid in solved:
            completed.update(keys)
    items = []
    for key, topic in TOPICS.items():
        if counts[key]:
            item = {k: v for k, v in topic.items() if k != "tags"}
            item["problem_count"] = counts[key]
            if solved is not None:
                item["solved_count"] = completed[key]
            items.append(item)
    return {"items": items}
