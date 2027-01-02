"""Permission-scoped comparisons of immutable public revisions and review candidates."""
import json
from . import attribution, publications, source_registry


def preview(value):
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


def excerpt(text, offset):
    start = max(0, min(offset - 60, len(text) - 260))
    return ("…" if start else "") + text[start:start + 260] + ("…" if start + 260 < len(text) else "")


def compare(base, candidate, permissions, *, review=False, db=None):
    before, after = (json.loads(row["document"]) for row in (base, candidate))
    changes = []

    def add(field, left, right):
        if left == right:
            return
        a, b = preview(left), preview(right)
        first = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
        changes.append({"field": field, "before": excerpt(a, first), "after": excerpt(b, first)})

    if "problems.content.view" in permissions:
        # An old notice moving out of the note is not a change of source.
        for document in (before, after):
            if db is not None and document.get("attribution_id"):
                document["attribution"] = source_registry.load(db, document)
            else:
                attribution.separate(document)
        for field, key in [("기본 언어", "default_language"), ("알고리즘 분류", "algorithm_ids"),
                           ("지문 이미지", "assets")]:
            add(field, before.get(key), after.get(key))
        if not review:  # Credits are maintained on the publication, outside Editor packages.
            add("출처·기여자", before.get("attribution"), after.get("attribution"))
            if "source" in candidate.keys():
                meta = json.loads(candidate["source"] or "{}").get("package_source") or {}
                if isinstance(meta, dict) and (catalog := meta.get("source_catalog")):
                    add("대회 출처와 부문", catalog["before"], catalog["after"])
        def statement(prefix, left, right):
            add(prefix + "제목", left.get("title"), right.get("title"))
            if left.get("statement") == right.get("statement"):
                return
            count = len(changes)
            a, b = (publications.parse_statement(doc.get("statement") or "", str) for doc in (left, right))
            for field, key in [("지문", "description"), ("입력", "input"), ("출력", "output"),
                               ("예제", "examples"), ("노트", "note"), ("출처", "source")]:
                add(prefix + field, a[key], b[key])
            if len(changes) == count:
                add(prefix + "지문 원문", left.get("statement"), right.get("statement"))
        statement("", before, after)
        left, right = before.get("translations") or {}, after.get("translations") or {}
        for lang in sorted(left.keys() | right.keys()):
            statement(lang + " · ", left.get(lang, {}), right.get(lang, {}))

    if "problems.judge.view" in permissions:
        for field, key in [("시간 제한 (ms)", "time_limit_ms"), ("메모리 제한 (MB)", "memory_limit_mb"),
                           ("사용 언어", "languages")]:
            add(field, before.get(key), after.get(key))
        old, new = (json.loads(row["judge_spec"]) for row in (base, candidate))
        def tests(spec):
            return {item.get("index", i): {k: v for k, v in item.items() if k not in ("input", "output")}
                    for i, item in enumerate(spec.get("testcases", []), start=1)}
        a, b = tests(old), tests(new)
        added, deleted = b.keys() - a.keys(), a.keys() - b.keys()
        changed = {i for i in a.keys() & b.keys() if a[i] != b[i]}
        for label, indices in [("테스트 추가", added), ("테스트 삭제", deleted), ("테스트 수정", changed)]:
            if indices:
                changes.append({"field": label, "count": len(indices), "indices": sorted(indices)})
        def resources(spec):
            return {item.get("name", str(i)): {k: v for k, v in item.items() if k != "path"}
                    for i, item in enumerate(spec.get("resources", []))}
        a, b = resources(old), resources(new)
        for name in sorted(a.keys() | b.keys()):
            add("채점 자료 · " + name, a.get(name), b.get(name))
        labels = {"language_resource_limits": "언어별 제한", "subtasks": "서브태스크", "score_mode": "채점 방식"}
        for key in sorted((old.keys() | new.keys()) - {"testcases", "resources"}):
            add(labels.get(key, key), old.get(key), new.get(key))
    return changes
