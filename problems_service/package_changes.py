"""Rebuild immutable native packages and their private Editor source snapshot.

No code is executed and no database or stored source archive is changed. The
caller must validate the resulting archive with Core before publishing it.
"""
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import stat
import tempfile
import zipfile
from .package_reader import open_package

from .publications import archive_path

MAX_ARCHIVE = MAX_UNPACKED = 2 * 1024**3
MAX_FILE = 128 * 1024**2
MAX_MANIFEST = 8 * 1024**2
MAX_ENTRIES = 20_000
CHUNK = 1024**2
from .judge_catalog import ACTIVE_LANGUAGES, PROFILES, CATALOG_ID, CATALOG_DIGEST, canonical_language, migrate_languages, migrate_limit_keys
LANGUAGES = set(ACTIVE_LANGUAGES)
FIELDS = {"time_limit_ms", "memory_limit_mb", "languages", "language_resource_limits", "subtasks", "testcases"}
RESERVED = {"testlib.h", "editor.json", "problem.xml", "TESTLIB-LICENSE", "program", "editor-project.json",
            *("std-" + name + ".cpp" for name in ("wcmp", "fcmp", "ncmp", "rcmp4", "rcmp6", "rcmp9"))}
META = re.compile(r"^\s*<!--ZOJ_META:(.*?)-->\s*", re.S)
ASSET = re.compile(r"asset://(asset-\d+)")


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


def safe_path(name):
    if (not isinstance(name, str) or not name or len(name) > 240 or "\\" in name or ":" in name
            or any(ord(c) < 32 for c in name) or any(p in {"", ".", ".."} for p in name.split("/"))):
        raise ValueError("패키지 파일 경로가 올바르지 않습니다.")


class Native:
    def __init__(self, path, stack):
        if path.stat().st_size > MAX_ARCHIVE:
            raise ValueError("문제 ZIP은 2 GiB까지 지원합니다.")
        if re.fullmatch(r"[a-f0-9]{64}", path.stem):
            with path.open("rb") as original:
                if hashlib.file_digest(original, "sha256").hexdigest() != path.stem:
                    raise ValueError("보존된 원본 ZIP의 무결성 검사가 실패했습니다.")
        self.zip = stack.enter_context(open_package(path))
        infos = self.zip.infolist()
        if len(infos) > MAX_ENTRIES or sum(i.file_size for i in infos) > MAX_UNPACKED:
            raise ValueError("문제 ZIP의 파일 수 또는 압축 해제 크기가 한도를 초과했습니다.")
        names = set()
        for info in infos:
            safe_path(info.filename)
            mode = info.external_attr >> 16
            if (info.filename in names or info.is_dir() or stat.S_ISLNK(mode)
                    or stat.S_IFMT(mode) not in {0, stat.S_IFREG} or info.flag_bits & 1
                    or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                    or info.file_size > (MAX_MANIFEST if info.filename == "manifest.json" else MAX_FILE)):
                raise ValueError("허용되지 않는 ZIP 항목입니다.")
            names.add(info.filename)
        self.manifest = json.loads(self.zip.read("manifest.json"))
        if (self.manifest.get("format") != "zoj-problem" or self.manifest.get("version") != 1
                or set(self.manifest) != {"format", "version", "problem", "assets", "testcase_sets", "files"}):
            raise ValueError("지원하지 않는 native 문제 ZIP입니다.")
        self.files = {item["path"]: item for item in self.manifest["files"]}
        if len(self.files) != len(self.manifest["files"]) or names != {"manifest.json", *self.files}:
            raise ValueError("ZIP과 파일 목록이 다릅니다.")
        for name, item in self.files.items():
            if (type(item.get("size")) is not int or item["size"] != self.zip.getinfo(name).file_size
                    or not re.fullmatch(r"[a-f0-9]{64}", item.get("sha256", ""))):
                raise ValueError("패키지 파일 메타데이터가 올바르지 않습니다.")

    def payload(self, name):
        item = self.files[name]
        return {**item, "source": self, "member": name}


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
    for native in manifest["testcase_sets"]:
        cases = native["testcases"]
        wanted = {(payloads[c["input"]]["sha256"], payloads[c["output"]]["sha256"]) for c in cases}
        candidates = [(len(wanted & {(t.get("input_sha"), t.get("answer_sha")) for t in ts.get("tests", {}).values()}), name)
                      for name, ts in old_sets.items() if name not in names]
        match = max(candidates, default=(0, ""))
        name = match[1] if match[0] else ("tests" if native["is_active"] else "tests_v" + str(native["version"]))
        while name in names:
            name += "_copy"
        names.add(name)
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
        if len(inp) > 65536 or len(out) > 65536 or len(note) > 200:
            raise ValueError("현재 예제는 Editor 문서 길이 한도를 벗어납니다.")
        ih, oh = sample_blob(inp), sample_blob(out)
        candidates = [t for ts in prepared.values() for t in ts["tests"].values()
                      if t["input_sha"] == ih and t["answer_sha"] == oh]
        test = candidates[0] if candidates else {"index": ordinal, "input_sha": ih, "answer_sha": oh,
                                               "command": "", "group": "", "points": 0}
        test.update(sample=True, description=ASSET.sub(lambda m: image_names[m[1]], note),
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
    return {"format": "zoj-editor-source-v1", "verified": False, "document": doc, "source_document": deepcopy(doc),
            "revision": number, "document_hash": hashlib.sha256(encoded(doc)).hexdigest(),
            "blobs": {sha: item["path"] for sha, item in by_sha.items()}}


def _build_candidate_package(destination: Path, revision: dict, *, changes: dict, uploaded_files: dict[str, Path]) -> None:
    if not isinstance(changes, dict) or set(changes) - FIELDS or not isinstance(uploaded_files, dict):
        raise ValueError("지원하지 않는 채점 변경 항목입니다.")
    source_path = archive_path(revision["digest"])
    asset_path = archive_path(revision.get("asset_digest") or revision["digest"])
    destination = Path(destination)
    if destination.resolve() in {source_path.resolve(), asset_path.resolve()}:
        raise ValueError("보존된 원본 패키지는 덮어쓸 수 없습니다.")
    with ExitStack() as stack:
        source = Native(source_path, stack)
        images = source if source_path == asset_path else Native(asset_path, stack)
        manifest = deepcopy(source.manifest)
        payloads = {name: source.payload(name) for name in source.files}
        old_asset = next((a for a in manifest["assets"] if a["original_filename"] == "editor-project.json"), None)
        old = json.loads(source.zip.read(old_asset["file"])) if old_asset else None
        if old and old.get("format") != "zoj-editor-source-v1":
            raise ValueError("Editor 원본 문서 형식이 올바르지 않습니다.")
        manifest["assets"] = [a for a in manifest["assets"] if a is not old_asset]
        if old_asset:
            payloads.pop(old_asset["file"], None)
        document = json.loads(revision["document"]) if isinstance(revision["document"], str) else deepcopy(revision["document"])
        spec = json.loads(revision["judge_spec"]) if isinstance(revision["judge_spec"], str) else deepcopy(revision["judge_spec"])
        stamp = datetime.now(timezone.utc).isoformat()

        def add_asset(path, payload, *, filename, category, mime=None):
            payloads[path] = {**payload, "path": path}
            ident = "asset-" + str(max([int(a["id"].split("-")[1]) for a in manifest["assets"]] or [0]) + 1)
            item = {"id": ident, "file": path, "original_filename": filename, "category": category,
                    "mime_type": mime or mimetypes.guess_type(filename)[0] or "application/octet-stream",
                    "asset_status": "active", "created_at": stamp}
            manifest["assets"].append(item)
            return ident

        image_map = {}
        for ident, item in document.get("assets", {}).items():
            existing = next((a for a in manifest["assets"] if images is source and a["id"] == ident and a["file"] == item["path"]), None)
            if existing:
                image_map[ident] = ident
            else:
                payload = images.payload(item["path"])
                suffix = Path(item["path"]).suffix[:12] or ".bin"
                path = "current-assets/" + payload["sha256"] + suffix
                image_map[ident] = add_asset(path, payload, filename="image_" + ident.replace("-", "_") + suffix,
                                             category="assets", mime=item["mime_type"])
        rewrite = lambda text: ASSET.sub(lambda m: "asset://" + image_map[m[1]], text)
        problem = manifest["problem"]
        problem.update(title=document["title"], statement=rewrite(document["statement"]),
                       time_limit_ms=document["time_limit_ms"], memory_limit_mb=document["memory_limit_mb"],
                       allowed_languages=document["languages"], language_resource_limits=spec.get("language_resource_limits", {}),
                       default_statement_language=document.get("default_language", "ko"),
                       statement_translations={code: {"title": item.get("title", ""), "statement": rewrite(item["statement"])}
                                               for code, item in document.get("translations", {}).items()})
        for key in ("time_limit_ms", "memory_limit_mb"):
            if key in changes:
                problem[key] = integer(changes[key], 100 if key == "time_limit_ms" else 4, 15000 if key == "time_limit_ms" else 1024)
        if "languages" in changes:
            value = changes["languages"]
            if not isinstance(value, list) or not value or any(not isinstance(v, str) for v in value) or len(set(value)) != len(value) or any(v not in LANGUAGES for v in value):
                raise ValueError("제출 언어를 확인해 주세요.")
            problem["allowed_languages"] = list(value)
        if "language_resource_limits" in changes:
            limits = changes["language_resource_limits"]
            if not isinstance(limits, dict) or set(limits) - LANGUAGES:
                raise ValueError("언어별 제한을 확인해 주세요.")
            for value in limits.values():
                if not isinstance(value, dict) or set(value) - {"time_limit_ms", "memory_limit_mb", "disable_auto_adjustment"}:
                    raise ValueError("언어별 제한 필드가 올바르지 않습니다.")
                for key in ("time_limit_ms", "memory_limit_mb"):
                    if value.get(key) is not None:
                        integer(value[key], 100 if key == "time_limit_ms" else 16, 10000 if key == "time_limit_ms" else 1024)
                if "disable_auto_adjustment" in value and type(value["disable_auto_adjustment"]) is not bool:
                    raise ValueError("자동 보정 설정을 확인해 주세요.")
            problem["language_resource_limits"] = deepcopy(limits)

        active = [item for item in manifest["testcase_sets"] if item["is_active"]]
        if len(active) != 1:
            raise ValueError("활성 테스트 세트 하나가 필요합니다.")
        active = active[0]
        cases = {case["display_order"]: case for case in active["testcases"]}
        used_slots = set()

        def uploaded(slot, index, field):
            if not isinstance(slot, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", slot) or slot not in uploaded_files:
                raise ValueError("업로드한 테스트 파일을 찾을 수 없습니다.")
            path = Path(uploaded_files[slot])
            size = path.stat().st_size
            if size > MAX_FILE or not path.is_file():
                raise ValueError("개별 테스트 파일은 128 MiB까지 지원합니다.")
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            target = f"current-tests/{index}/{field}-{digest}"
            payloads[target] = {"path": target, "size": size, "sha256": digest, "local": path}
            used_slots.add(slot)
            return target

        operations = changes.get("testcases", {})
        if not isinstance(operations, dict) or set(operations) - {"replace", "add", "delete"}:
            raise ValueError("지원하지 않는 테스트 변경입니다.")
        if any(not isinstance(value, list) or len(value) > 1000 for value in operations.values()):
            raise ValueError("테스트 변경 목록은 1,000개 이하로 입력해 주세요.")
        deleted, replaced = set(), set()
        for index in operations.get("delete", []):
            integer(index, 1, 1_000_000)
            if index not in cases or index in deleted:
                raise ValueError("삭제할 테스트 번호를 확인해 주세요.")
            deleted.add(index)
        for item in operations.get("replace", []):
            if not isinstance(item, dict) or set(item) - {"index", "input_slot", "output_slot"} or not ({"input_slot", "output_slot"} & set(item)):
                raise ValueError("교체할 테스트 파일을 확인해 주세요.")
            index = integer(item.get("index"), 1, 1_000_000)
            if index not in cases or index in deleted | replaced:
                raise ValueError("교체할 테스트 번호를 확인해 주세요.")
            replaced.add(index)
            for field in ("input", "output"):
                if field + "_slot" in item:
                    cases[index][field] = uploaded(item[field + "_slot"], index, field)
        for index in deleted:
            del cases[index]
        next_index = max([case["display_order"] for case in active["testcases"]] or [0]) + 1
        for item in operations.get("add", []):
            if not isinstance(item, dict) or set(item) != {"input_slot", "output_slot"}:
                raise ValueError("새 테스트 입력과 정답을 모두 업로드해 주세요.")
            cases[next_index] = {"display_order": next_index, "input": uploaded(item["input_slot"], next_index, "input"),
                                 "output": uploaded(item["output_slot"], next_index, "output"),
                                 "time_limit_ms_override": None, "memory_limit_mb_override": None}
            next_index += 1
        if not cases or len(cases) > 1000 or set(uploaded_files) != used_slots:
            raise ValueError("활성 테스트는 1~1,000개이며 업로드 파일을 모두 연결해야 합니다.")
        active["testcases"] = list(cases.values())
        active["subtasks"] = subtasks(changes.get("subtasks", active.get("subtasks", [])), list(cases))

        snapshot = editor_snapshot(manifest, old, payloads, revision.get("number", 0))
        # Every retained payload must remain explicitly referenced in native
        # metadata, including blobs used only by private Editor component tests.
        needed = {a["file"] for a in manifest["assets"]}
        for ts in manifest["testcase_sets"]:
            needed.update(path for case in ts["testcases"] for path in (case["input"], case["output"]))
        for name in list(payloads):
            if name not in needed:
                item = payloads[name]
                add_asset(name, item, filename="blob-" + item["sha256"] + ".bin", category="package-files/package-resource")
        data = encoded(snapshot)
        add_asset("private/current-editor-project.json", {"bytes": data, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()},
                  filename="editor-project.json", category="package-files/package-resource", mime="application/json")
        manifest["files"] = [{k: item[k] for k in ("path", "size", "sha256")} for item in payloads.values()]
        body = encoded(manifest)
        if (len(body) > MAX_MANIFEST or len(payloads) + 1 > MAX_ENTRIES
                or any(p["size"] > MAX_FILE for p in payloads.values())
                or sum(p["size"] for p in payloads.values()) + len(body) > MAX_UNPACKED):
            raise ValueError("변경 패키지의 파일·메타데이터·전체 크기 한도를 초과했습니다.")
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = stack.enter_context(tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".package-", suffix=".zip", delete=False))
        stack.callback(Path(temporary.name).unlink, missing_ok=True)
        with zipfile.ZipFile(temporary.name, "w", zipfile.ZIP_DEFLATED) as output:
            for name, item in payloads.items():
                digest, size = hashlib.sha256(), 0
                with output.open(name, "w") as target:
                    if "bytes" in item:
                        chunks = (item["bytes"],)
                        source_stream = None
                    else:
                        source_stream = item["local"].open("rb") if "local" in item else item["source"].zip.open(item["member"])
                        chunks = iter(lambda: source_stream.read(CHUNK), b"")
                    try:
                        for chunk in chunks:
                            size += len(chunk)
                            if size > item["size"]:
                                raise ValueError("패키지 파일의 크기가 변경되었습니다.")
                            digest.update(chunk)
                            target.write(chunk)
                    finally:
                        if source_stream is not None:
                            source_stream.close()
                if size != item["size"] or digest.hexdigest() != item["sha256"]:
                    raise ValueError("패키지 파일의 무결성 검사가 실패했습니다.")
            output.writestr("manifest.json", body)
        if Path(temporary.name).stat().st_size > MAX_ARCHIVE:
            raise ValueError("문제 ZIP은 2 GiB까지 지원합니다.")
        temporary.close()
        os.replace(temporary.name, destination)


def build_candidate_package(destination: Path, revision: dict, *, changes: dict, uploaded_files: dict[str, Path]) -> None:
    try:
        _build_candidate_package(destination, revision, changes=changes, uploaded_files=uploaded_files)
    except (KeyError, TypeError, IndexError, UnicodeError, zipfile.BadZipFile) as error:
        raise ValueError("문제 패키지 또는 변경 자료의 구조를 확인해 주세요.") from error
