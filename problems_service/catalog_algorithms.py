"""Spoiler-safe catalog tags, keyed by origin so title changes keep their tags."""

import json
import logging
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException

from .config import settings

LABELS = {
    "implementation": "구현", "simulation": "시뮬레이션", "strings": "문자열",
    "parsing": "파싱", "sorting": "정렬", "bruteforce": "완전 탐색",
    "greedy": "그리디", "dp": "다이나믹 프로그래밍", "backtracking": "백트래킹",
    "divide": "분할 정복", "binary_search": "이분 탐색", "two_pointers": "투 포인터",
    "prefix_sum": "누적 합", "sweep": "스위핑", "bitmask": "비트마스킹",
    "math": "수학", "number_theory": "정수론", "combinatorics": "조합론",
    "probability": "확률과 기댓값", "geometry": "기하학", "linear_algebra": "선형대수",
    "numerical": "수치해석", "game": "게임 이론", "constructive": "구성적 알고리즘",
    "data_structures": "자료 구조", "hash": "해시", "stack": "스택", "queue": "큐와 덱",
    "heap": "우선순위 큐", "dsu": "분리 집합", "segment_tree": "세그먼트 트리",
    "fenwick": "펜윅 트리", "trie": "트라이", "tree": "트리",
    "graph": "그래프", "bfs": "너비 우선 탐색", "dfs": "깊이 우선 탐색",
    "shortest_path": "최단 경로", "dijkstra": "다익스트라", "mst": "최소 스패닝 트리",
    "topological": "위상 정렬", "scc": "강한 연결 요소", "matching": "이분 매칭",
    "flow": "네트워크 플로우", "string_matching": "문자열 매칭",
    "fft": "고속 푸리에 변환",
}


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


def for_problem(row):
    tags = _index().get(f"{row['source_kind']}:{row['source_id']}", ())
    return [{"id": key, "label": label} for key, label in LABELS.items() if key in tags]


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
    return " AND (p.source_kind || ':' || p.source_id) IN (SELECT value FROM json_each(?))", (json.dumps(sources),)
