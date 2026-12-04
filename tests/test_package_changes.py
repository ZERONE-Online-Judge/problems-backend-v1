from copy import deepcopy
import hashlib
import json
from pathlib import Path
import zipfile

import pytest

from problems_service import package_changes as changes
from problems_service.config import settings


def sha(data):
    return hashlib.sha256(data).hexdigest()


def native(tmp_path, *, snapshot=False, label="Original", image=b"image"):
    files = {"checker.cpp": b'#include "testlib.h"\nint main(){return 0;}',
             "testlib.h": b"// vendor", "main.cpp": b"int main(){}", "gen.cpp": b"// generator",
             "diagram.png": image, "1.in": b"1\n", "1.out": b"2\n", "2.in": b"3\n", "2.out": b"4\n"}
    assets = []

    def asset(name, category):
        ident = "asset-" + str(len(assets) + 1)
        assets.append(dict(id=ident, file=name, original_filename=name, mime_type="image/png" if name.endswith("png") else "text/plain",
            category=category, asset_status="active", created_at="2026-01-01T00:00:00+00:00"))
        return ident

    for name, role in (("checker.cpp", "checker"), ("testlib.h", "package-resource"), ("main.cpp", "main-solution"), ("gen.cpp", "generator")):
        asset(name, "package-files/" + role)
    image_id = asset("diagram.png", "assets")
    metadata = {"inputDescription": "입력", "outputDescription": "출력", "note": "출처: [원본](https://contest.zoj.kr/)",
                "examples": [{"input": "1\n", "output": "2\n"}]}
    problem = dict(problem_code="A", title=label, statement="<!--ZOJ_META:" + json.dumps(metadata, ensure_ascii=False) + "-->\n본문 ![그림](asset://" + image_id + ")",
        time_limit_ms=1000, memory_limit_mb=128, display_order=1, allowed_languages=["cpp17", "python311"], language_resource_limits={})
    cases = [{"display_order": i, "input": f"{i}.in", "output": f"{i}.out", "time_limit_ms_override": None, "memory_limit_mb_override": None} for i in (1, 2)]
    if snapshot:
        doc = {"info": {"name": label, "time_limit_ms": 1000, "memory_limit_mb": 128},
               "files": {"gen.cpp": {"name": "gen.cpp", "kind": "source", "language": "cpp17", "sha256": sha(files["gen.cpp"]), "size": len(files["gen.cpp"])}},
               "solutions": {}, "statements": {}, "checker": "std::wcmp", "validator": "", "interactor": "",
               "testsets": {"tests": {"script": "gen > $", "tests": {str(i): {"index": i, "input_sha": sha(files[f"{i}.in"]), "answer_sha": sha(files[f"{i}.out"]), "command": f"gen {i}", "sample": i==1} for i in (1,2)}}}}
        files["snapshot.json"] = json.dumps({"format": "zoj-editor-source-v1", "verified": True, "document": doc, "source_document": doc, "blobs": {}}).encode()
        ident = asset("snapshot.json", "package-files/package-resource")
        assets[-1]["original_filename"] = "editor-project.json"
    manifest = dict(format="zoj-problem", version=1, problem=problem, assets=assets,
                    testcase_sets=[dict(version=1, is_active=True, testcases=cases)],
                    files=[dict(path=name, size=len(data), sha256=sha(data)) for name,data in files.items()])
    path = tmp_path / (label + ".zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items(): archive.writestr(name, data)
        archive.writestr("manifest.json", json.dumps(manifest).encode())
    digest = sha(path.read_bytes())
    stored = settings.data_dir / "packages" / (digest + ".zip")
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(path.read_bytes())
    document = dict(title=label, statement=problem["statement"], time_limit_ms=1000, memory_limit_mb=128,
                    languages=["cpp17", "python311"], default_language="ko", translations={},
                    assets={image_id: {"path": "diagram.png", "mime_type": "image/png"}})
    revision = dict(digest=digest, asset_digest=digest, document=json.dumps(document),
                    judge_spec=json.dumps({"language_resource_limits": {}}), number=2)
    return revision, manifest


@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    return tmp_path


def read(path):
    with zipfile.ZipFile(path) as package:
        manifest = json.loads(package.read("manifest.json"))
        snapshot_asset = next(a for a in manifest["assets"] if a["original_filename"] == "editor-project.json")
        snapshot = json.loads(package.read(snapshot_asset["file"]))
        names = set()
        for item in manifest["files"]:
            payload = package.read(item["path"])
            assert len(payload) == item["size"] and sha(payload) == item["sha256"]
            names.add(item["path"])
        assert names | {"manifest.json"} == set(package.namelist())
        assert changes.references(snapshot["document"]) <= {item["sha256"] for item in manifest["files"]}
        referenced = {a["file"] for a in manifest["assets"]}
        referenced.update(p for s in manifest["testcase_sets"] for c in s["testcases"] for p in (c["input"], c["output"]))
        assert referenced == names
        return manifest, snapshot


@pytest.mark.parametrize("snapshot", [False, True])
def test_current_export_has_an_unverified_complete_editor_snapshot_without_mutating_source(context, snapshot):
    revision, original = native(context, snapshot=snapshot)
    original_bytes = changes.archive_path(revision["digest"]).read_bytes()
    output = context / "current.zip"
    changes.build_candidate_package(output, revision, changes={}, uploaded_files={})
    manifest, saved = read(output)
    assert saved["verified"] is False and saved["document"] == saved["source_document"]
    assert "출처" in saved["document"]["statements"]["korean"]["notes"]
    assert "asset://" not in saved["document"]["statements"]["korean"]["legend"]
    assert saved["document"]["files"]["gen.cpp"]["sha256"] == sha(b"// generator")
    assert len(saved["document"]["testsets"]["tests"]["tests"]) == 2
    assert saved["document"]["testsets"]["tests"]["tests"]["1"]["sample"] is True
    assert changes.archive_path(revision["digest"]).read_bytes() == original_bytes
    assert manifest["problem"]["allowed_languages"] == ["cpp17", "python311"]
    if snapshot:
        assert saved["document"]["testsets"]["tests"]["tests"]["1"]["command"] == "gen 1"


def test_current_statement_and_separate_asset_revision_are_preserved(context):
    old, _ = native(context, label="Older", image=b"old-image")
    revision, _ = native(context, label="Replacement", image=b"new-image")
    revision["asset_digest"] = old["digest"]
    document = json.loads(revision["document"])
    document.update(title="Corrected", statement=json.loads(old["document"])["statement"] + "\n수정된 본문")
    revision["document"] = json.dumps(document)
    output = context / "current.zip"
    changes.build_candidate_package(output, revision, changes={}, uploaded_files={})
    manifest, saved = read(output)
    assert manifest["problem"]["title"] == "Corrected" and "수정된 본문" in saved["document"]["statements"]["korean"]["legend"]
    image_id = changes.ASSET.search(manifest["problem"]["statement"])[1]
    asset = next(a for a in manifest["assets"] if a["id"] == image_id)
    with zipfile.ZipFile(output) as archive: assert archive.read(asset["file"]) == b"old-image"


def test_replacement_addition_deletion_and_judge_changes_are_synchronized(context):
    revision, _ = native(context, snapshot=True)
    slots = {}
    for name, data in {"replace": b"9\n", "newin": b"10\n", "newout": b"20\n"}.items():
        slots[name] = context / name
        slots[name].write_bytes(data)
    output = context / "candidate.zip"
    changes.build_candidate_package(output, revision, changes={"time_limit_ms": 2000, "languages": ["cpp17"],
        "language_resource_limits": {"cpp17": {"disable_auto_adjustment": True}},
        "testcases": {"replace": [{"index": 1, "input_slot": "replace"}], "delete": [2],
                      "add": [{"input_slot": "newin", "output_slot": "newout"}]}}, uploaded_files=slots)
    manifest, saved = read(output)
    assert manifest["problem"]["time_limit_ms"] == saved["document"]["info"]["time_limit_ms"] == 2000
    assert saved["document"]["language_resource_limits"] == {"cpp17": {"disable_auto_adjustment": True}}
    tests = saved["document"]["testsets"]["tests"]["tests"]
    assert list(tests) == ["1", "3"]
    assert tests["1"]["input_sha"] == sha(b"9\n") and tests["1"]["command"] == ""
    assert tests["3"]["answer_sha"] == sha(b"20\n")


@pytest.mark.parametrize("time_ms,memory_mb", [(250, 4), (15000, 4), (15000, 1024)])
def test_editor_base_limit_edits_roundtrip_without_rounding(context, time_ms, memory_mb):
    revision, _ = native(context, snapshot=True)
    output = context / "limits.zip"
    changes.build_candidate_package(output, revision,
        changes={"time_limit_ms": time_ms, "memory_limit_mb": memory_mb}, uploaded_files={})
    manifest, saved = read(output)
    for field, expected in (("time_limit_ms", time_ms), ("memory_limit_mb", memory_mb)):
        assert manifest["problem"][field] == saved["document"]["info"][field] == expected


@pytest.mark.parametrize("change", [{"time_limit_ms": 99}, {"time_limit_ms": 15001},
    {"memory_limit_mb": 3}, {"memory_limit_mb": 1025},
    {"language_resource_limits": {"cpp17": {"time_limit_ms": 15000}}},
    {"language_resource_limits": {"cpp17": {"memory_limit_mb": 4}}}])
def test_limit_expansion_keeps_invalid_base_and_language_limits_rejected(context, change):
    revision, _ = native(context, snapshot=True)
    output = context / "out.zip"
    output.write_bytes(b"existing")
    with pytest.raises(ValueError):
        changes.build_candidate_package(output, revision, changes=change, uploaded_files={})
    assert output.read_bytes() == b"existing"


@pytest.mark.parametrize("change", [{"unsupported": True}, {"testcases": {"delete": [1, 2]}},
    {"testcases": {"delete": [99]}}, {"testcases": {"replace": [{"index": 1, "input_slot": "missing"}]}},
    {"languages": []}, {"time_limit_ms": True}, {"language_resource_limits": {"cpp17": {"extra": 1}}}])
def test_invalid_changes_fail_closed_without_replacing_destination(context, change):
    revision, _ = native(context)
    output = context / "out.zip"
    output.write_bytes(b"existing")
    with pytest.raises(ValueError): changes.build_candidate_package(output, revision, changes=change, uploaded_files={})
    assert output.read_bytes() == b"existing"
    with pytest.raises(ValueError): changes.build_candidate_package(changes.archive_path(revision["digest"]), revision, changes={}, uploaded_files={})


def test_subtask_references_are_checked_after_deletion(context):
    revision, _ = native(context)
    output = context / "out.zip"
    invalid = [{"subtask_id": "one", "name": "one", "points": 100, "testcase_orders": [1, 2]}]
    with pytest.raises(ValueError, match="삭제"):
        changes.build_candidate_package(output, revision, changes={"subtasks": invalid, "testcases": {"delete": [2]}}, uploaded_files={})


def test_individual_and_manifest_limits_remain_bounded(context, monkeypatch):
    revision, _ = native(context)
    assert changes.MAX_FILE == 128*1024**2 and changes.MAX_ARCHIVE == changes.MAX_UNPACKED == 2*1024**3
    assert changes.MAX_MANIFEST == 8*1024**2
    monkeypatch.setattr(changes, "MAX_MANIFEST", 8)
    with pytest.raises(ValueError): changes.build_candidate_package(context / "out.zip", revision, changes={}, uploaded_files={})


def test_actual_individual_file_boundary_is_streamed(context):
    revision, _ = native(context)
    uploaded = context / "large.in"
    with uploaded.open("wb") as file:
        file.seek(changes.MAX_FILE - 1)
        file.write(b"\0")
    output = context / "out.zip"
    change = {"testcases": {"replace": [{"index": 1, "input_slot": "input"}]}}
    changes.build_candidate_package(output, revision, changes=change, uploaded_files={"input": uploaded})
    with zipfile.ZipFile(output) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        first = manifest["testcase_sets"][0]["testcases"][0]
        assert archive.getinfo(first["input"]).file_size == changes.MAX_FILE
    checksum = sha(output.read_bytes())
    with uploaded.open("ab") as file: file.write(b"x")
    with pytest.raises(ValueError, match="128 MiB"):
        changes.build_candidate_package(output, revision, changes=change, uploaded_files={"input": uploaded})
    assert sha(output.read_bytes()) == checksum


def test_native_file_corruption_cannot_replace_destination(context):
    revision, manifest = native(context)
    path = changes.archive_path(revision["digest"])
    with zipfile.ZipFile(path) as source:
        files = {name: source.read(name) for name in source.namelist()}
    files["1.in"] = b"x\n"  # Same length, wrong declared SHA.
    with zipfile.ZipFile(path, "w") as target:
        for name, content in files.items(): target.writestr(name, content)
    destination = context / "out.zip"
    destination.write_bytes(b"preserve")
    with pytest.raises(ValueError, match="무결성"):
        changes.build_candidate_package(destination, revision, changes={}, uploaded_files={})
    assert destination.read_bytes() == b"preserve"


def test_standard_checker_setting_survives_an_editor_export(context):
    revision, manifest = native(context, snapshot=True)
    original = changes.archive_path(revision["digest"])
    with zipfile.ZipFile(original) as source:
        files = {name: source.read(name) for name in source.namelist() if name != "manifest.json"}
    files["std-wcmp.cpp"] = files.pop("checker.cpp")
    for item in manifest["files"]:
        if item["path"] == "checker.cpp": item["path"] = "std-wcmp.cpp"
    for item in manifest["assets"]:
        if item["file"] == "checker.cpp":
            item.update(file="std-wcmp.cpp", original_filename="std-wcmp.cpp")
    changed = context / "standard.zip"
    with zipfile.ZipFile(changed, "w") as archive:
        for name, content in files.items(): archive.writestr(name, content)
        archive.writestr("manifest.json", json.dumps(manifest))
    digest = sha(changed.read_bytes())
    changes.archive_path(digest).write_bytes(changed.read_bytes())
    revision.update(digest=digest, asset_digest=digest)
    output = context / "out.zip"
    changes.build_candidate_package(output, revision, changes={}, uploaded_files={})
    _, saved = read(output)
    assert saved["document"]["checker"] == "std::wcmp"
