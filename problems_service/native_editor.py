"""Reconstruct Editor documents from active native problem data.

Shared with editor-backend-v1/app/native_editor.py. Keep both copies identical.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from .judge_catalog import ACTIVE_LANGUAGES, PROFILES, CATALOG_ID, CATALOG_DIGEST, canonical_language, migrate_languages, migrate_limit_keys
RESERVED = {"testlib.h", "editor.json", "problem.xml", "TESTLIB-LICENSE", "program", "editor-project.json",
            *("std-" + name + ".cpp" for name in ("wcmp", "fcmp", "ncmp", "rcmp4", "rcmp6", "rcmp9"))}
META = re.compile(r"^\s*<!--ZOJ_META:(.*?)-->\s*", re.S)
ASSET = re.compile(r"asset://(asset-\d+)")
MAX_SAMPLE_NOTE_LENGTH = 2000


def inferred_source_language(name):
    # An extension identifies a family, never a precise version. Preserve the
    # established family defaults and read their extensions from the catalog.
    families = ("c99", "cpp17", "python311", "java8", "kotlin", "javascript",
                "typescript", "csharp", "go", "rust2024")
    extensions = {PROFILES[language]["sourceExtension"]: language for language in families}
    extensions.update({".cpp": "cpp17", ".cxx": "cpp17", ".c++": "cpp17"})
    extension = Path(name).suffix
    if extension == ".C":
        return "cpp17"
    return extensions.get(extension.lower(), "text")


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("허용 범위의 정수를 입력해 주세요.")
    return value


def references(value):
    result = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"sha256", "input_sha", "answer_sha", "output_sha"} and item:
                result.add(item)
            else:
                result.update(references(item))
    elif isinstance(value, list):
        for item in value:
            result.update(references(item))
    return result


def subtasks(values, orders):
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError("서브태스크는 100개 이하로 입력해 주세요.")
    if not values:
        return []
    ids, covered = set(), set()
    total = 0
    for item in values:
        if (not isinstance(item, dict) or set(item) != {"subtask_id", "name", "points", "testcase_orders"}
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", item.get("subtask_id", ""))
                or item["subtask_id"] in ids or not isinstance(item["name"], str) or not 1 <= len(item["name"]) <= 120
                or not isinstance(item["testcase_orders"], list) or not item["testcase_orders"]):
            raise ValueError("서브태스크 설정을 확인해 주세요.")
        ids.add(item["subtask_id"])
        total += integer(item["points"], 1, 100)
        members = [integer(n, 1, 1_000_000) for n in item["testcase_orders"]]
        if len(set(members)) != len(members) or set(members) - set(orders):
            raise ValueError("서브태스크가 삭제되었거나 중복된 테스트를 참조합니다.")
        covered.update(members)
    if total != 100 or covered != set(orders):
        raise ValueError("서브태스크는 모든 테스트를 포함하고 합계가 100점이어야 합니다.")
    return deepcopy(values)


def statement(text, title, image_names, tutorial=""):
    metadata = {}
    match = META.match(text)
    if match:
        metadata = json.loads(match[1])
        text = text[match.end():]
    rewrite = lambda value: ASSET.sub(lambda m: image_names[m[1]], value)
    return {"name": title, "legend": rewrite(text), "input": rewrite(str(metadata.get("inputDescription") or "")),
            "output": rewrite(str(metadata.get("outputDescription") or "")), "notes": rewrite(str(metadata.get("note") or "")),
            "tutorial": rewrite(tutorial), "scoring": "", "interaction": "", "show_in_review": True}


def editor_snapshot(manifest, old, payloads, number):
    doc = deepcopy(old.get("document")) if old else None
    if not isinstance(doc, dict):
        doc = {"info": {}, "files": {}, "solutions": {}, "testsets": {}, "statements": {},
               "checker": "", "validator": "", "interactor": "", "extra_validators": [],
               "validator_tests": {}, "checker_tests": {}, "materials": {}}
    problem = manifest["problem"]
    # Editor's document schema is narrower than native ZOJ. Never round limits,
    # truncate a statement, or silently change an unsupported scoring condition.
    if (len(problem["title"]) > 200 or not 250 <= problem["time_limit_ms"] <= 15000
            or problem["time_limit_ms"] % 50 or not 4 <= problem["memory_limit_mb"] <= 1024):
        raise ValueError("현재 제목·제한은 Editor 문서가 지원하는 범위를 벗어납니다.")
    doc["info"].update(name=problem["title"], time_limit_ms=problem["time_limit_ms"], memory_limit_mb=problem["memory_limit_mb"])
    doc["info"]["points_enabled"] = any(item.get("subtasks") for item in manifest["testcase_sets"])
    doc["info"]["checker_percent"] = False
    doc["info"]["interactive"] = False
    doc["interactor"] = ""
    doc["catalog_id"], doc["catalog_digest"] = CATALOG_ID, CATALOG_DIGEST
    doc["language_resource_limits"] = migrate_limit_keys(problem.get("language_resource_limits", {}))
    for section in ("files", "solutions"):
        for source in doc[section].values():
            source["language"] = canonical_language(source["language"])
            policy = source.get("resource_policy")
            if isinstance(policy, dict) and isinstance(policy.get("languages"), list):
                policy["languages"] = migrate_languages(policy["languages"])
    by_sha = {item["sha256"]: item for item in payloads.values()}
    for field in ("files", "solutions"):
        if any(item.get("sha256") not in by_sha for item in doc[field].values()):
            raise ValueError("Editor 원본 파일의 체크섬을 찾을 수 없습니다.")
    used = set(doc["files"]) | set(doc["solutions"])

    def source_file(asset, kind, *, solution=False):
        payload = payloads[asset["file"]]
        target = doc["solutions" if solution else "files"]
        language = canonical_language(asset.get("source_language"))
        if language and language not in ACTIVE_LANGUAGES and language != "text":
            raise ValueError("Editor에서 지원하는 소스 언어를 명시해 주세요.")
        matching = [name for name,item in target.items() if item["sha256"] == payload["sha256"]
                    and (solution or item["kind"] == kind)]
        original_name = asset["original_filename"]
        # Editor exports auxiliary files as native package resources. Keep their
        # original names and build flags when the very same file is re-exported.
        original = target.get(original_name)
        if (kind == "resource" and original and original["kind"] == "aux"
                and original["sha256"] == payload["sha256"] and original["size"] == payload["size"]):
            return original_name
        known = original_name if original_name in matching else next((name for name in matching
                    if not language or target[name]["language"] == language), None)
        if known:
            if language:
                target[known]["language"] = language
            return known
        raw = asset["original_filename"]
        if kind == "resource" and (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", raw) or ".." in raw):
            raise ValueError("리소스 파일명을 변경하면 include 경로가 달라집니다. Editor에서 지원하는 파일명으로 먼저 정리해 주세요.")
        name = raw if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", raw) and ".." not in raw and raw not in RESERVED else "imported_" + str(len(used) + 1) + Path(raw).suffix[:12]
        while name in used:
            name = "imported_" + str(len(used) + 1) + "_" + hashlib.sha256(name.encode()).hexdigest()[:8] + Path(raw).suffix[:12]
        used.add(name)
        language = language or inferred_source_language(name)
        item = {"name": name, "kind": kind, "language": language, "sha256": payload["sha256"], "size": payload["size"]}
        if solution:
            item["tag"] = "MA" if asset["category"] == "package-files/main-solution" else {
                "verification-solutions/accepted": "OK", "verification-solutions/wrong_answer": "WA",
                "verification-solutions/time_limit_exceeded": "TL", "verification-solutions/memory_limit_exceeded": "ML",
            }.get(asset["category"], "WA")
            item["extra_tags"] = {}
            if item["tag"] == "MA" and any(s.get("tag") == "MA" for s in target.values()):
                item["tag"] = "OK"
        target[name] = item
        # Freshly renamed execution resources must agree with native metadata.
        if kind != "statement":
            asset["original_filename"] = name
        return name

    image_names = {}
    for asset in manifest["assets"]:
        category = asset["category"]
        if category in {"assets", "editorial-assets"}:
            image_names[asset["id"]] = source_file(asset, "statement")
        elif category in {"package-files/checker", "package-files/validator", "package-files/interactor", "package-files/generator"}:
            if (category == "package-files/checker" and old and doc.get("checker", "").startswith("std::")
                    and asset["original_filename"] == "std-" + doc["checker"].removeprefix("std::") + ".cpp"):
                continue  # Preserve the existing Editor standard-checker choice.
            name = source_file(asset, "source")
            role = category.split("/")[-1]
            if role == "interactor":
                if asset.get("asset_status", "active") != "active":
                    continue
                doc["info"]["interactive"] = True
            if role in {"checker", "validator", "interactor"}:
                doc[role] = name
        elif category.startswith("verification-solutions/") or category in {"package-files/main-solution", "package-files/brute-solution", "package-files/wrong-solution"}:
            source_file(asset, "source", solution=True)
        elif (category == "package-files/package-resource" and asset["original_filename"] not in RESERVED
              and not re.fullmatch(r"blob-[a-f0-9]{64}\.bin", asset["original_filename"])):
            source_file(asset, "resource")
    if len(doc["files"]) > 200 or len(doc["solutions"]) > 200:
        raise ValueError("Editor 파일 분류당 200개 한도를 초과했습니다.")
    languages = {problem.get("default_statement_language", "ko"): {
        "title": problem["title"], "statement": problem["statement"], "tutorial": problem.get("editorial", "")}}
    languages.update({code: {**item, "tutorial": problem.get("editorial_translations", {}).get(code, "")}
                      for code, item in problem.get("statement_translations", {}).items()})
    aliases = {"ko": "korean", "en": "english", "ja": "japanese", "zh": "chinese"}
    old_languages = {aliases.get(code, code): item for code, item in languages.items()}
    doc["statements"] = {code: statement(item["statement"], item.get("title") or problem["title"], image_names, item.get("tutorial", ""))
                         for code, item in old_languages.items()}
    if any(len(s["legend"]) > 262144 or len(s["tutorial"]) > 262144 or any(len(s[k]) > 65536 for k in ("input", "output", "notes"))
           for s in doc["statements"].values()):
        raise ValueError("현재 지문은 Editor 문서의 길이 한도를 벗어납니다.")
    for field in ("common_statement", "common_tutorial", "translation_source", "translation_reviews"):
        doc.pop(field, None)  # Current native text already includes common sections.

    old_sets = doc["testsets"]
    prepared, names = {}, set()
    # Choose the live suite before matching older versions with overlapping
    # checksums. Editor defaults to the first set on verification and export.
    active_name = None
    for native in sorted(manifest["testcase_sets"], key=lambda ts: not ts["is_active"]):
        cases = native["testcases"]
        wanted = {(payloads[c["input"]]["sha256"], payloads[c["output"]]["sha256"]) for c in cases}
        candidates = [(len(wanted & {(t.get("input_sha"), t.get("answer_sha")) for t in ts.get("tests", {}).values()}), name)
                      for name, ts in old_sets.items() if name not in names]
        match = max(candidates, default=(0, ""))
        name = match[1] if match[0] else ("tests" if native["is_active"] else "tests_v" + str(native["version"]))
        while name in names:
            name += "_copy"
        names.add(name)
        if native["is_active"]:
            active_name = name
        previous = deepcopy(old_sets.get(name, {}))
        old_tests = previous.get("tests", {})
        tests = {}
        for case in cases:
            index = integer(case["display_order"], 1, 1000)
            if case.get("time_limit_ms_override") is not None or case.get("memory_limit_mb_override") is not None:
                raise ValueError("테스트별 제한은 현재 Editor 문서로 정확히 복원할 수 없습니다.")
            before = old_tests.get(str(index), {})
            inp, out = payloads[case["input"]]["sha256"], payloads[case["output"]]["sha256"]
            item = {**before, "index": index, "input_sha": inp, "answer_sha": out}
            if (before.get("input_sha"), before.get("answer_sha")) != (inp, out):
                item["command"] = ""
            item.setdefault("sample", False)
            tests[str(index)] = item
        previous.update(script="", tests=tests, order=[c["display_order"] for c in cases])
        groups = native.get("subtasks") or []
        if groups:
            # Nested/disjoint native groups map exactly to Editor dependencies.
            members = {g["subtask_id"]: set(g["testcase_orders"]) for g in groups}
            for a, left in members.items():
                for b, right in members.items():
                    if a != b and left & right and not (left < right or right < left):
                        raise ValueError("겹치는 서브태스크를 Editor 그룹으로 정확히 복원할 수 없습니다.")
            rules = {}
            for ordinal, group in enumerate(groups, 1):
                gid = "group_" + str(ordinal)
                inner = [g for g in groups if members[g["subtask_id"]] < members[group["subtask_id"]]]
                own = members[group["subtask_id"]] - set().union(*(members[g["subtask_id"]] for g in inner))
                if not own:
                    raise ValueError("고유 테스트가 없는 서브태스크는 Editor에서 복원할 수 없습니다.")
                for index in own:
                    tests[str(index)].update(group=gid, points=group["points"] if index == min(own) else 0)
                rules[gid] = {"points_policy": "COMPLETE_GROUP", "feedback_policy": "COMPLETE",
                              "dependencies": ["group_" + str(groups.index(g) + 1) for g in inner]}
            previous.update(groups_enabled=True, groups=rules)
        else:
            previous.update(groups_enabled=False, groups={})
            for item in tests.values():
                item.update(group="", points=0)
        prepared[name] = previous
    if active_name is None:
        # A draft may have examples and old versions but no judge cases yet.
        active_name = "tests"
        while active_name in names:
            active_name += "_new"
        prepared = {active_name: {"tests": {}, "script": ""}, **prepared}
    doc["testsets"] = prepared
    # Native example text is independent of the active judge suite. Preserve it
    # as Editor sample tests, adding private sample blobs when it was never a
    # judge testcase rather than silently dropping it on legacy imports.
    match = META.match(problem["statement"])
    examples = json.loads(match[1]).get("examples", []) if match else []
    for ts in prepared.values():
        for test in ts["tests"].values():
            test["sample"] = False
    samples = {}

    def sample_blob(text):
        data = text.encode()
        digest = hashlib.sha256(data).hexdigest()
        if digest not in by_sha:
            path = "private/editor-blobs/" + digest
            payload = {"path": path, "size": len(data), "sha256": digest, "bytes": data}
            payloads[path] = by_sha[digest] = payload
        return digest

    if not isinstance(examples, list) or len(examples) > 1000:
        raise ValueError("Editor에서 복원할 예제를 확인해 주세요.")
    for ordinal, example in enumerate(examples, 1):
        if not isinstance(example, dict) or not all(isinstance(example.get(k, ""), str) for k in ("input", "output", "note")):
            raise ValueError("예제 형식이 올바르지 않습니다.")
        inp, out, note = (example.get(k, "") for k in ("input", "output", "note"))
        description = ASSET.sub(lambda m: image_names[m[1]], note)
        if len(inp) > 65536 or len(out) > 65536 or len(description) > MAX_SAMPLE_NOTE_LENGTH:
            raise ValueError("현재 예제는 Editor 문서 길이 한도를 벗어납니다.")
        ih, oh = sample_blob(inp), sample_blob(out)
        candidates = [t for t in prepared[active_name]["tests"].values()
                      if t["input_sha"] == ih and t["answer_sha"] == oh]
        test = candidates[0] if candidates else {"index": ordinal, "input_sha": ih, "answer_sha": oh,
                                               "command": "", "group": "", "points": 0}
        test.update(sample=True, description=description,
                    statement_input=inp, statement_output=out, verify_statement_io=True)
        if not candidates:
            samples[str(ordinal)] = test
    if samples:
        name = "statement_samples"
        while name in prepared:
            name += "_copy"
        prepared[name] = {"script": "", "tests": samples, "groups_enabled": False, "groups": {}, "order": [t["index"] for t in samples.values()]}
    if len(prepared) > 20:
        raise ValueError("Editor 테스트 세트 20개 한도를 초과했습니다.")
    # Drop references whose named scopes disappeared while retaining file/unit
    # resources and original generator sources wherever their identities survive.
    for solution in doc["solutions"].values():
        solution["extra_tags"] = {k: v for k, v in solution.get("extra_tags", {}).items() if k in prepared}
        solution["group_tags"] = {}
    for material in doc.get("materials", {}).values():
        material["testsets"] = [name for name in material.get("testsets", []) if name in prepared]
    missing = references(doc) - set(by_sha)
    if missing:
        raise ValueError("Editor 문서가 누락된 파일을 참조합니다.")
    return {"active_testset": active_name, "format": "zoj-editor-source-v1", "verified": False, "document": doc, "source_document": deepcopy(doc),
            "revision": number, "document_hash": hashlib.sha256(encoded(doc)).hexdigest(),
            "blobs": {sha: item["path"] for sha, item in by_sha.items()}}
