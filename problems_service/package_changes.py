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

from . import catalog_algorithms
from .publications import archive_path

MAX_ARCHIVE = MAX_UNPACKED = 2 * 1024**3
MAX_FILE = 128 * 1024**2
MAX_MANIFEST = 8 * 1024**2
MAX_ENTRIES = 20_000
CHUNK = 1024**2
from .judge_catalog import ACTIVE_LANGUAGES, CATALOG_ID, CATALOG_DIGEST
from .native_editor import ASSET, editor_snapshot, encoded, inferred_source_language, integer, references, subtasks
LANGUAGES = set(ACTIVE_LANGUAGES)
FIELDS = {"time_limit_ms", "memory_limit_mb", "languages", "language_resource_limits", "subtasks", "testcases"}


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
        # The approved selection can be newer than the immutable uploaded ZIP.
        # Keep private Editor notes, never copy tags from the solved.ac feed.
        approved = catalog_algorithms.local_ids(document.get("algorithm_ids"))
        if approved:
            info = snapshot["document"]["info"]
            tags = info.get("tags", [])
            notes = [t for t in tags if not catalog_algorithms.canonical_ids([t])]
            if set(catalog_algorithms.canonical_ids(tags)) != set(approved):
                if len(notes) + len(approved) > 30:
                    raise ValueError("기존 메모와 알고리즘 분류가 에디터의 태그 30개 제한을 초과합니다.")
                info["tags"] = [*notes, *(catalog_algorithms.LABELS[key] for key in approved)]
                snapshot["source_document"]["info"]["tags"] = info["tags"].copy()
                snapshot["document_hash"] = hashlib.sha256(encoded(snapshot["document"])).hexdigest()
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
