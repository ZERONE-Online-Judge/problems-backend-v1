import hashlib
import json
from io import BytesIO
import zipfile

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from problems_service import core_judge, management, publications, sso
from problems_service.config import settings
from problems_service.db import connect, init_db, now
from problems_service.main import app


BASE = "/api/internal/core-admin/problems"
TOKEN = "private-core-admin-key-" + "x"*32
PERMISSIONS = {"problems.content.view","problems.content.update","problems.judge.view","problems.judge.update","problems.rejudge"}


def package(title, data=b"original", *, count=1):
    file = BytesIO()
    spec = {"testcases":[],"resources":[],"subtasks":[],"language_resource_limits":{}}
    with zipfile.ZipFile(file,"w") as archive:
        for index in range(1,count+1):
            inp, out = data+bytes([index]),b"42\n"
            a,b=f"{index}.in",f"{index}.out"
            archive.writestr(a,inp)
            archive.writestr(b,out)
            spec["testcases"].append({"index":index,"input":a,"output":b,"input_sha":hashlib.sha256(inp).hexdigest(),"answer_sha":hashlib.sha256(out).hexdigest()})
        archive.writestr("checker.cpp",b"checker")
    spec["resources"]=[{"name":"checker.cpp","path":"checker.cpp","sha256":hashlib.sha256(b"checker").hexdigest(),"role":"checker"}]
    doc={"title":title,"statement":title,"translations":{},"default_language":"ko","time_limit_ms":1000,"memory_limit_mb":64,"languages":["python311"]}
    return file.getvalue(),{"document":doc,"judge":spec}


@pytest.fixture
def setup(monkeypatch,tmp_path):
    monkeypatch.setattr(settings,"data_dir",tmp_path)
    monkeypatch.setattr(settings,"core_admin_token",SecretStr(TOKEN))
    init_db()
    raw,validated=package("Original")
    digest=hashlib.sha256(raw).hexdigest()
    publications.archive_path(digest).write_bytes(raw)
    with connect() as db:
        db.execute("""INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,title,
                    document,judge_spec,status,requested_at) VALUES(1,'contest','contest/source',1,?,'author','author','Original',?,?,'approved',?)""",
                   (digest,json.dumps(validated["document"]),json.dumps(validated["judge"]),now()))
    access={"permissions":set(PERMISSIONS),"account_id":"manager","can_access_admin":True}
    calls=[]
    def identity(action,body):
        assert action=="admin-access"
        calls.append(body)
        if body["session_token"]!="real-session":
            raise HTTPException(401,"로그인이 필요합니다.")
        return {**access,"permissions":sorted(access["permissions"])}
    monkeypatch.setattr(sso,"call",identity)
    client=TestClient(app)
    client.headers.update({"Authorization":"Bearer "+TOKEN,"X-Core-Admin-Session":"real-session","X-Core-Admin-Actor":"manager"})
    return client,access,raw,validated,calls


def propose(client, **values):
    result=client.post(BASE+"/1/proposals",json={"kind":"package","expected_revision":1,"reason":"테스트 보완",**values})
    assert result.status_code==201,result.text
    return BASE+"/1/proposals/"+result.json()["data"]["id"]


def validate(client,path,monkeypatch):
    raw,validated=package("Replacement",b"updated",count=2)
    seen=[]
    def check(file):
        seen.append(file.read())
        return validated
    monkeypatch.setattr(core_judge,"validate_package",check)
    response=client.put(path+"/package",content=raw,headers={"Content-Type":"application/zip"})
    assert response.status_code==200,response.text
    assert client.post(path+"/validate").status_code==202
    assert management.process_validation()
    response=client.get(path)
    assert response.json()["data"]["status"]=="validated",response.text
    assert seen==[raw]
    return raw,validated


def test_private_bridge_and_live_sso_actor_are_both_required(setup):
    client,access,_,_,calls=setup
    assert client.get(BASE,headers={"Authorization":"Bearer wrong"}).status_code==401
    assert calls==[]
    assert client.get(BASE,headers={"X-Core-Admin-Session":"wrong"}).status_code==401
    assert client.get(BASE,headers={"X-Core-Admin-Actor":"forged-manager"}).status_code==403
    access["can_access_admin"]=False
    assert client.get(BASE).status_code==403


def test_view_and_write_permissions_have_no_implicit_grants(setup):
    client,access,*_=setup
    access["permissions"]={"problems.content.view"}
    assert client.get(BASE+"/1").status_code==200
    assert client.get(BASE+"/1/judge").status_code==403
    assert client.patch(BASE+"/1/statement",json={"expected_revision":1,"reason":"r","changes":{"statement":"x"}}).status_code==403
    access["permissions"]={"problems.content.update"}
    assert client.get(BASE+"/lookup?problem_id=1").status_code==200
    assert client.get(BASE).status_code==403
    assert client.get(BASE+"/1/statement").status_code==403
    updated=client.patch(BASE+"/1/statement",json={"expected_revision":1,"reason":"정정","changes":{"statement":"x"}})
    assert updated.status_code==200 and updated.json()["data"]["revision"]==2
    assert "document" not in updated.json()["data"]
    access["permissions"]={"problems.judge.view"}
    assert client.get(BASE+"/1/judge").status_code==200
    assert client.get(BASE+"/1").status_code==403
    access["permissions"]={"problems.rejudge"}
    assert client.get(BASE+"/lookup?problem_id=1").status_code==200
    assert client.get(BASE+"/1").status_code==403
    assert client.get(BASE+"/1/judge").status_code==403
    assert client.get(BASE).status_code==403


def test_revalidation_during_every_operation_and_own_receipts_only(setup):
    client,access,*_=setup
    access["permissions"]={"problems.judge.update"}
    path=propose(client)
    assert client.get(path).status_code==200
    assert client.get(BASE+"/1/judge").status_code==403
    access["account_id"]="other-manager"
    assert client.get(path,headers={"X-Core-Admin-Actor":"other-manager"}).status_code==403
    assert client.post(path+"/apply",headers={"X-Core-Admin-Actor":"other-manager"},json={"expected_revision":1,"reason":"r"}).status_code==403
    access["account_id"]="manager"
    access["permissions"]=set()
    assert client.put(path+"/package",content=b"zip",headers={"Content-Type":"application/zip"}).status_code==403
    assert client.post(path+"/validate").status_code==403


def test_package_proposal_is_atomic_idempotent_and_preserves_identity(setup,monkeypatch):
    client,access,*_=setup
    path=propose(client)
    raw,validated=validate(client,path,monkeypatch)
    data=client.get(path).json()["data"]
    assert data["diff"]=={"content_changed":False,"judge_changed":True,"testcases_before":1,"testcases_after":2}
    body={"expected_revision":1,"reason":"검증 후 적용"}
    response=client.post(path+"/apply",json=body)
    assert response.status_code==200,response.text
    assert response.json()["data"]["revision_detail"]["number"]==2
    assert client.post(path+"/apply",json=body).json()==response.json()
    public=client.get("/api/problems/1",headers={"Authorization":""}).json()
    assert public["title"]=="Original" and public["revision"]==2
    with connect() as db:
        assert db.execute("SELECT count(*) FROM publications").fetchone()[0]==1
        assert db.execute("SELECT count(*) FROM problem_revisions").fetchone()[0]==2
        assert db.execute("SELECT count(*) FROM problem_revision_audit").fetchone()[0]==1
        assert db.execute("SELECT source_id FROM publications").fetchone()[0]=="contest/source"
        current=db.execute("SELECT digest FROM publications").fetchone()[0]
        assert publications.archive_path(current).read_bytes()==raw


def test_content_change_needs_additional_permission_at_apply_time(setup,monkeypatch):
    client,access,*_=setup
    path=propose(client,preserve_statement=False)
    validate(client,path,monkeypatch)
    access["permissions"]={"problems.judge.update"}
    restricted=client.get(path).json()["data"]["diff"]
    assert restricted["content_changed"] and set(restricted)=={"content_changed","judge_changed"}
    assert client.post(path+"/apply",json={"expected_revision":1,"reason":"r"}).status_code==403
    access["permissions"].add("problems.content.update")
    assert client.post(path+"/apply",json={"expected_revision":1,"reason":"r"}).status_code==200
    assert client.get("/api/problems/1",headers={"Authorization":""}).json()["title"]=="Replacement"


@pytest.mark.parametrize("replace_image", [False, True])
def test_image_payload_changes_require_content_permission_but_repacking_does_not(setup, monkeypatch, replace_image):
    client, access, original, validated, _ = setup
    document = {**validated["document"], "assets": {"asset-1": {"path": "image.png", "mime_type": "image/png"}}}

    def with_image(data, repack=False):
        target = BytesIO()
        with zipfile.ZipFile(BytesIO(original)) as source, zipfile.ZipFile(target, "w") as out:
            for name in source.namelist(): out.writestr(name, source.read(name))
            out.writestr("image.png", data)
            out.writestr("manifest.json", json.dumps({"files": [{"path": "image.png", "size": len(data),
                                                                  "sha256": hashlib.sha256(data).hexdigest()}]}))
            if repack: out.comment = b"different ZIP container, unchanged problem"
        return target.getvalue()

    baseline = with_image(b"same-image")
    digest = hashlib.sha256(baseline).hexdigest()
    publications.archive_path(digest).write_bytes(baseline)
    with connect() as db:
        db.execute("UPDATE publications SET digest=?,document=? WHERE id=1", (digest, json.dumps(document)))
    path = propose(client, preserve_statement=False)
    candidate = with_image(b"replacement" if replace_image else b"same-image", repack=True)
    monkeypatch.setattr(core_judge, "validate_package", lambda source: {"document": document, "judge": validated["judge"]})
    assert client.put(path + "/package", content=candidate, headers={"Content-Type": "application/zip"}).status_code == 200
    assert client.post(path + "/validate").status_code == 202
    assert management.process_validation()
    access["permissions"] = {"problems.judge.update"}
    receipt = client.get(path).json()["data"]
    assert receipt["status"] == "validated" and receipt["diff"]["content_changed"] is replace_image
    applied = client.post(path + "/apply", json={"expected_revision": 1, "reason": "검증한 자료 반영"})
    assert applied.status_code == (403 if replace_image else 200)


def test_stale_proposal_cannot_overwrite_a_newer_statement(setup,monkeypatch):
    client,*_=setup
    path=propose(client)
    validate(client,path,monkeypatch)
    assert client.patch(BASE+"/1/statement",json={"expected_revision":1,"reason":"先 수정","changes":{"statement":"newer"}}).status_code==200
    assert client.post(path+"/apply",json={"expected_revision":1,"reason":"r"}).status_code==409
    assert client.get("/api/problems/1",headers={"Authorization":""}).json()["description"]=="newer"
    with connect() as db:
        assert db.execute("SELECT count(*) FROM problem_revisions").fetchone()[0]==2


def test_raw_stream_limits_do_not_publish_or_leave_partial_files(setup,monkeypatch):
    client,*_=setup
    path=propose(client)
    monkeypatch.setattr(publications,"MAX_PACKAGE",4)
    assert client.put(path+"/package",content=b"12345",headers={"Content-Type":"application/zip"}).status_code==413
    assert client.get(path).json()["data"]["status"]=="awaiting_upload"
    assert list((settings.data_dir/"proposals").rglob("tmp*"))==[]
    assert client.put(path+"/package",content=b"1234",headers={"Content-Type":"application/zip"}).status_code==200
    assert client.put(path+"/files/input",content=b"x").status_code==422
    testcase=propose(client,kind="testcase",changes={"testcases":{"replace":[{"index":1,"input_slot":"input"}]}})
    monkeypatch.setattr(management,"MAX_FILE",4)
    assert client.put(testcase+"/files/input",content=b"12345").status_code==413
    assert client.put(testcase+"/files/input",content=b"1234").status_code==200
    assert client.put(testcase+"/files/output",content=b"1234").status_code==413


def test_validation_receipts_survive_retry_and_hide_candidate_raw_metadata(setup,monkeypatch):
    client,*_=setup
    path=propose(client)
    assert client.put(path+"/package",content=b"zip",headers={"Content-Type":"application/zip"}).status_code==200
    assert client.post(path+"/validate").status_code==202
    monkeypatch.setattr(core_judge,"validate_package",lambda file: (_ for _ in ()).throw(HTTPException(503)))
    for attempt in range(3):
        assert management.process_validation()
        with connect() as db:
            db.execute("UPDATE problem_change_proposals SET next_attempt_at=0")
        data=client.get(path).json()["data"]
        assert data["status"]==("validating" if attempt<2 else "failed")
        assert "validated" not in data and "document" not in data and "digest" not in data


def test_testcase_file_access_is_scoped_bounded_and_uses_real_sha_ids(setup,monkeypatch):
    client,access,raw,validated,_=setup
    listed=client.get(BASE+"/1/testcases").json()["data"]
    assert listed["total"]==1
    item=listed["items"][0]["input"]
    assert item["id"]==validated["judge"]["testcases"][0]["input_sha"]
    monkeypatch.setattr(management,"PREVIEW",4)
    response=client.get(BASE+"/1/files/"+item["id"]+"?preview=true")
    assert response.json()["data"]["truncated"] and len(response.json()["data"]["content"])<=4
    assert client.get(BASE+"/1/files/"+"f"*64).status_code==404
    assert client.get(BASE+"/1/package?original=true").content==raw
    access["permissions"]={"problems.content.view"}
    assert client.get(BASE+"/1/files/"+item["id"]).status_code==403


def test_management_worker_builds_judge_and_case_candidates_and_exports_current_editor_state(setup,monkeypatch,tmp_path):
    from test_package_changes import native, read
    client,access,*_=setup
    initial,manifest=native(tmp_path,snapshot=False,label="Current")

    def normalized(manifest):
        problem=manifest["problem"]
        files={entry["path"]:entry for entry in manifest["files"]}
        active=next(item for item in manifest["testcase_sets"] if item["is_active"])
        doc={"title":problem["title"],"statement":problem["statement"],"time_limit_ms":problem["time_limit_ms"],
             "memory_limit_mb":problem["memory_limit_mb"],"languages":problem.get("allowed_languages"),
             "translations":{},"default_language":"ko","assets":json.loads(initial["document"])["assets"]}
        cases=[{"index":case["display_order"],"input":case["input"],"output":case["output"],
                "input_sha":files[case["input"]]["sha256"],"answer_sha":files[case["output"]]["sha256"]} for case in active["testcases"]]
        return {"document":doc,"judge":{"testcases":cases,"resources":[],"subtasks":active.get("subtasks",[]),
                "language_resource_limits":problem.get("language_resource_limits",{})}}

    initial_validated=normalized(manifest)
    with connect() as db:
        db.execute("UPDATE publications SET digest=?,title=?,document=?,judge_spec=? WHERE id=1",
                   (initial["digest"],"Current",json.dumps(initial_validated["document"]),json.dumps(initial_validated["judge"])))
    candidates=[]
    def core_validate(file):
        with zipfile.ZipFile(file) as candidate:
            manifest=json.loads(candidate.read("manifest.json"))
            candidates.append(manifest)
            snapshot_asset=next(item for item in manifest["assets"] if item["original_filename"]=="editor-project.json")
            snapshot=json.loads(candidate.read(snapshot_asset["file"]))
            assert snapshot["verified"] is False
            assert snapshot["document"]==snapshot["source_document"]
        return normalized(manifest)
    monkeypatch.setattr(core_judge,"validate_package",core_validate)
    path=propose(client,kind="judge",changes={"time_limit_ms":2000,"memory_limit_mb":256})
    assert client.post(path+"/validate").status_code==202
    assert management.process_validation()
    assert client.get(path).json()["data"]["status"]=="validated"
    assert client.post(path+"/apply",json={"expected_revision":1,"reason":"제한 수정"}).status_code==200
    assert client.get("/api/problems/1",headers={"Authorization":""}).json()["time_limit_ms"]==2000
    path=propose(client,expected_revision=2,kind="testcase",changes={"testcases":{"replace":[{"index":1,"input_slot":"input"}],"delete":[2],
                 "add":[{"input_slot":"added_input","output_slot":"added_output"}]}})
    for slot,body in (("input",b"9\n"),("added_input",b"10\n"),("added_output",b"20\n")):
        assert client.put(path+"/files/"+slot,content=body).status_code==200
    assert client.post(path+"/validate").status_code==202
    assert management.process_validation()
    assert client.get(path).json()["data"]["status"]=="validated"
    assert client.post(path+"/apply",json={"expected_revision":2,"reason":"테스트 수정"}).status_code==200
    current_cases=client.get(BASE+"/1/testcases").json()["data"]
    assert [item["index"] for item in current_cases["items"]]==[1,3]
    first=current_cases["items"][0]["input"]["id"]
    assert client.get(BASE+"/1/files/"+first).content==b"9\n"
    exported=client.get(BASE+"/1/package")
    assert exported.status_code==200,exported.text[:100]
    saved=tmp_path/"current-export.zip"
    saved.write_bytes(exported.content)
    exported_manifest,snapshot=read(saved)
    assert exported_manifest["problem"]["time_limit_ms"]==2000
    assert snapshot["verified"] is False
    assert len(candidates)==2


def test_attribution_is_revisioned_and_localized_without_rewriting_judge_data(setup):
    client, access, _, validated, _ = setup
    path = BASE + "/1/statement"
    doc = validated["document"]
    doc["contest_import"] = {"contest_title": "Original Cup"}

    def statement(note):
        return "<!--ZOJ_META:" + json.dumps({"note": note, "inputDescription": "input"}) + "-->\nBody"

    doc["statement"] = statement("<p>해설</p>\n\n출처 · [원문](https://example.org) · CC-BY · 한국어 번역 및 편집 ZOJ")
    doc["translations"]["en"] = {"title": "English", "statement": statement("Source · Original · Formatting by ZOJ")}
    with connect() as db:
        db.execute("UPDATE publications SET document=? WHERE id=1", (json.dumps(doc),))

    def public():
        return client.get("/api/problems/1", headers={"Authorization": ""}).json()

    def card():
        return client.get("/api/problems", headers={"Authorization": ""}).json()["items"][0]

    def save(rev, **changes):
        return client.patch(path, json={"expected_revision": rev, "reason": "출처 수정", "changes": changes})

    assert card()["source_label"] == "Original Cup"
    assert public()["note"] == "<p>해설</p>"
    assert public()["statement_translations"]["en"]["note"] == ""
    first = client.get(path).json()["data"]
    assert first["original_label"] == "Original Cup" and first["reports"] == []
    data = first["document"]["attribution"]
    assert data["sources"] == {"ko": "[원문](https://example.org) · CC-BY", "en": "Original"}
    assert public()["source"] == data["sources"]["ko"]
    assert public()["statement_translations"]["en"]["source"] == "Original"
    assert public()["contributors"] == data["credits"] == [{"kind": "ko_translation_edit", "name": "ZOJ"}]
    assert "example.org" not in first["document"]["statement"]
    data.update(label="New Cup", credits=[{"kind": "author", "name": "Jane Doe"},
                {"kind": "reviewer", "name": "@foo"}, {"kind": "correction", "name": "@bar"}])
    data["sources"]["en"] = "New source"
    access["permissions"].remove("problems.content.update")
    assert save(1, attribution=data).status_code == 403
    access["permissions"].add("problems.content.update")
    assert save(1, attribution=dict(data, credits=data["credits"] * 2)).status_code == 422
    assert save(1, attribution=dict(data, credits=[{"kind": "reviewer", "name": "@"}])).status_code == 422
    assert save(1, attribution=data).status_code == 200
    assert save(1, attribution=data).status_code == 409
    assert save(2, statement="New statement").status_code == 200
    item = public()
    assert item["source"] == data["sources"]["ko"] and item["note"] == ""
    assert item["statement_translations"]["en"]["source"] == "New source"
    assert item["source_label"] == card()["source_label"] == "New Cup"
    assert client.get(BASE).json()["data"]["items"][0]["source_label"] == "New Cup"
    assert item["contributors"] == [{"kind": "author", "name": "Jane Doe"},
                                    {"kind": "reviewer", "handle": "foo"}, {"kind": "correction", "handle": "bar"}]
    assert save(3, attribution={"label": "", "credits": [], "sources": {}}).status_code == 200
    assert not public()["source"] and not public()["contributors"] and card()["source_label"] is None
    assert save(4, attribution={"label": None, "credits": [], "sources": {}}).status_code == 200
    assert card()["source_label"] == "Original Cup"
    with connect() as db:
        assert db.execute("SELECT count(DISTINCT digest) FROM problem_revisions").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM problem_revision_audit").fetchone()[0] == 4


@pytest.mark.parametrize("preserve_statement", [True, False])
def test_changing_packages_preserves_attribution_override(setup, monkeypatch, preserve_statement):
    client, *_ = setup
    with connect() as db:
        doc = json.loads(db.execute("SELECT document FROM publications WHERE id=1").fetchone()[0])
        doc["contest_import"] = {"contest_title": "Original Cup"}
        db.execute("UPDATE publications SET document=? WHERE id=1", (json.dumps(doc),))
    fields = {"label": "Spring Cup", "sources": {"ko": "Original event"},
              "credits": [{"kind": "author", "name": "External"}]}
    saved = client.patch(BASE + "/1/statement", json={
        "expected_revision": 1, "reason": "기여자 등록", "changes": {"attribution": fields}})
    assert saved.status_code == 200
    proposal = client.post(BASE + "/1/proposals", json={
        "kind": "package", "expected_revision": 2, "reason": "자료 수정", "preserve_statement": preserve_statement})
    path = BASE + "/1/proposals/" + proposal.json()["data"]["id"]
    validate(client, path, monkeypatch)
    assert client.post(path + "/apply", json={"expected_revision": 2, "reason": "자료 적용"}).status_code == 200
    assert client.get(BASE + "/1/statement").json()["data"]["original_label"] == "Original Cup"
    assert client.get(BASE + "/1/statement").json()["data"]["document"]["attribution"] == fields


def test_source_path_change_audits_sections_without_replacing_package(setup):
    client, access, *_ = setup
    path = BASE + "/1/statement"
    original = client.get(path).json()["data"]["document"]["attribution"]

    def save(revision, catalog):
        return client.patch(path, json={"expected_revision": revision, "reason": "부문 정정",
                                       "changes": {"attribution": {**original, "catalog": catalog}}})

    origin = {"title": "Winter Cup", "url": "https://example.org", "year": 2027}
    section = {"stage": "본선", "division": "Open", "code": "A"}
    assert save(1, {**origin, "entries": [section, section]}).status_code == 422
    assert save(1, {**origin, "entries": [section]}).status_code == 200
    data = client.get(path).json()["data"]["placement"]
    assert data["source"]["series"] == "Winter Cup" and data["source"]["year"] == 2027
    assert data["entries"][0]["code"] == "A"
    assert client.get(path, params={"source_query": "winter"}).json()["data"]["sources"] == [data["source"]]
    corrected = {"source_id": data["source"]["id"], "entries": [{**section, "code": "B"}]}
    assert save(1, corrected).status_code == 409
    assert save(2, corrected).json()["data"]["revision"] == 3
    assert save(3, corrected).json()["data"]["revision"] == 3
    changes = client.get(BASE + "/1/revisions?number=3").json()["data"]["changes"]
    assert changes[0]["field"] == "대회 출처와 부문"
    assert '"code": "A"' in changes[0]["before"] and '"code": "B"' in changes[0]["after"]
    active = client.get("/api/problems/1", headers={"Authorization": ""}).json()
    assert active["source_path"]["sections"] == [{**section, "code": "B"}]
    assert save(3, None).status_code == 200
    assert client.get(path).json()["data"]["placement"] is None
    with connect() as db:
        assert not db.execute("SELECT * FROM source_entries WHERE problem_id=1").fetchall()
        assert db.execute("SELECT count(*) FROM problem_sources").fetchone()[0] == 1
        assert db.execute("SELECT count(DISTINCT digest) FROM problem_revisions").fetchone()[0] == 1
