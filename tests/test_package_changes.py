from copy import deepcopy
import hashlib
import json
from pathlib import Path
import zipfile

import pytest

from problems_service import package_changes as changes
from problems_service.config import settings
from problems_service.judge_catalog import ACTIVE_LANGUAGES, CATALOG_ID, CATALOG_DIGEST


def sha(data):
    return hashlib.sha256(data).hexdigest()


def native(tmp_path, *, snapshot=False, label="Original", image=b"image", interactive=False, auxiliary=False):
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
    if interactive:
        files["dialogue.cpp"] = b"// testlib interactor"
        asset("dialogue.cpp", "package-files/interactor")
        assets[-1].update(source_language="cpp20", runtime_profile_id=CATALOG_ID + ":cpp20")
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
        if auxiliary:
            for name, attach in (("sample-001.in", True), ("notes.txt", False)):
                files[name] = b"1\n"
                asset(name, "package-files/package-resource")
                doc["files"][name] = dict(name=name, kind="aux", language="text", attach_to_build=attach,
                                          sha256=sha(files[name]), size=len(files[name]))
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


def test_contest_export_preserves_long_sample_explanations_and_tags(context):
    revision, _ = native(context)
    document = json.loads(revision["document"])
    document["algorithm_ids"] = ["math"]
    note = "가" * 2000
    document["statement"] = "<!--ZOJ_META:" + json.dumps({
        "examples": [{"input": "1\n", "output": "2\n", "note": note}]
    }) + "-->\n본문"
    revision["document"] = json.dumps(document)
    path = context / "current.zip"
    changes.build_candidate_package(path, revision, changes={}, uploaded_files={})
    _, saved = read(path)
    doc = saved["source_document"]
    assert doc == saved["document"]
    assert doc["info"]["tags"] == ["수학"]
    assert doc["testsets"]["tests"]["tests"]["1"]["description"] == note
    document["statement"] = document["statement"].replace(json.dumps(note), json.dumps(note + "나"))
    revision["document"] = json.dumps(document)
    with pytest.raises(ValueError, match="예제는 Editor"):
        changes.build_candidate_package(context / "oversize.zip", revision, changes={}, uploaded_files={})


@pytest.mark.parametrize('language',ACTIVE_LANGUAGES)
def test_editor_snapshot_keeps_explicit_source_profiles_and_python_limits(context,language):
    revision,manifest=native(context)
    manifest['problem']['language_resource_limits']={'python311':{'time_limit_ms':777},
                                                     'python313':{'time_limit_ms':999}}
    source=next(asset for asset in manifest['assets'] if asset['category']=='package-files/main-solution')
    source['source_language']=language
    with zipfile.ZipFile(changes.archive_path(revision['digest'])) as package:
        payloads={entry['path']:{**entry,'bytes':package.read(entry['path'])} for entry in manifest['files']}
    document=changes.editor_snapshot(manifest,None,payloads,3)['document']
    assert document['solutions']['main.cpp']['language']==language
    assert document['language_resource_limits']==manifest['problem']['language_resource_limits']
    assert (document['catalog_id'],document['catalog_digest'])==(CATALOG_ID,CATALOG_DIGEST)


@pytest.mark.parametrize('extension,language',[
    ('.c','c99'),('.cpp','cpp17'),('.cc','cpp17'),('.cxx','cpp17'),('.C','cpp17'),
    ('.py','python311'),('.java','java8'),('.kt','kotlin'),('.js','javascript'),
    ('.ts','typescript'),('.cs','csharp'),('.go','go'),('.rs','rust2024'),('.JS','javascript'),
    ('.txt','text'),('.unknown','text')])
def test_untyped_native_assets_restore_their_supported_language_family(context,extension,language):
    revision,manifest=native(context)
    source=next(asset for asset in manifest['assets'] if asset['category']=='package-files/main-solution')
    source['original_filename']='untyped'+extension
    assert 'source_language' not in source
    with zipfile.ZipFile(changes.archive_path(revision['digest'])) as package:
        payloads={entry['path']:{**entry,'bytes':package.read(entry['path'])} for entry in manifest['files']}
    document=changes.editor_snapshot(manifest,None,payloads,3)['document']
    assert document['solutions']['untyped'+extension]['language']==language


@pytest.mark.parametrize('explicit,expected',[(None,'python313'),('python314','python314'),('java25','java25')])
def test_reused_source_bytes_keep_snapshot_version_or_explicit_new_version(context,explicit,expected):
    revision,manifest=native(context)
    with zipfile.ZipFile(changes.archive_path(revision['digest'])) as package:
        payloads={entry['path']:{**entry,'bytes':package.read(entry['path'])} for entry in manifest['files']}
    previous=changes.editor_snapshot(deepcopy(manifest),None,deepcopy(payloads),2)
    previous['document']['solutions']['main.cpp']['language']='python313'
    original=deepcopy(previous)
    source=next(asset for asset in manifest['assets'] if asset['category']=='package-files/main-solution')
    if explicit:
        source['source_language']=explicit
    restored=changes.editor_snapshot(manifest,previous,payloads,3)['document']
    assert restored['solutions']['main.cpp']['language']==expected
    assert previous==original


def test_identical_source_bytes_do_not_collapse_distinct_explicit_versions(context):
    from problems_service.judge_catalog import PROFILES
    revision,manifest=native(context)
    with zipfile.ZipFile(changes.archive_path(revision['digest'])) as package:
        payloads={entry['path']:{**entry,'bytes':package.read(entry['path'])} for entry in manifest['files']}
    previous=changes.editor_snapshot(deepcopy(manifest),None,deepcopy(payloads),2)
    prototype=previous['document']['solutions']['main.cpp']
    native_source=next(asset for asset in manifest['assets'] if asset['category']=='package-files/main-solution')
    manifest['assets'].remove(native_source)
    previous['document']['solutions']={}
    expected={}
    for index,language in enumerate(ACTIVE_LANGUAGES):
        name=language+PROFILES[language]['sourceExtension']
        previous['document']['solutions'][name]={**prototype,'name':name,'language':language}
        manifest['assets'].append({**native_source,'id':'asset-'+str(100+index),'original_filename':name,
                                  'source_language':language})
        expected[name]=language
    original=deepcopy(previous)
    restored=changes.editor_snapshot(manifest,previous,payloads,3)['document']
    assert {name:source['language'] for name,source in restored['solutions'].items()}==expected
    assert previous==original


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


@pytest.mark.parametrize("snapshot", [True, False])
def test_interactive_revision_keeps_actor_on_editor_export(context, snapshot):
    revision, _ = native(context, snapshot=snapshot, interactive=True)
    output = context / "interactive.zip"
    changes.build_candidate_package(output, revision, changes={}, uploaded_files={})
    manifest, saved = read(output)
    doc = saved["document"]
    assert doc["info"]["interactive"]
    name = doc["interactor"]
    assert doc["files"][name]["language"] == "cpp20"
    actor, = [a for a in manifest["assets"] if a["category"] == "package-files/interactor"]
    assert actor["original_filename"] == name
    assert actor["runtime_profile_id"] == CATALOG_ID + ":cpp20"


@pytest.mark.parametrize("replace", [False, True])
def test_auxiliary_resources_keep_editor_names_and_build_flags(context, replace):
    revision, _ = native(context, snapshot=True, auxiliary=True)
    output = context / "edited.zip"
    inp = context / "input"
    inp.write_bytes(b"9\n")
    patch = {"testcases": {"replace": [{"index": 2, "input_slot": "replacement"}]}}
    changes.build_candidate_package(output, revision, changes=patch if replace else {},
                                    uploaded_files={"replacement": inp} if replace else {})
    manifest, saved = read(output)
    for name, attach in (("sample-001.in", True), ("notes.txt", False)):
        matching = [a for a in manifest["assets"] if a["original_filename"] == name]
        assert len(matching) == 1 and matching[0]["file"] == name
        source = saved["document"]["files"][name]
        assert source["kind"] == "aux" and source["attach_to_build"] is attach
        assert not any(item["kind"] == "resource" and item["sha256"] == source["sha256"]
                       for item in saved["document"]["files"].values())
