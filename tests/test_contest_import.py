from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
import zipfile

import pytest
from fastapi import HTTPException

from problems_service.config import settings
from problems_service.db import connect, init_db, now
from problems_service import publications
from tools import import_contests as tool

ACTOR = "15d6b0da-f703-4f9c-b62c-4f1bef19e67e"
HEPC, ZOAC = list(tool.AUTHORIZED)


def write_zip(path, title, *, stamp=(2026, 1, 1, 0, 0, 0), changed=False):
    metadata = {"inputDescription": "두 수", "outputDescription": "합", "note": "기존 노트", "examples": [{"input": "1 2\n", "output": "3\n"}]}
    document = dict(title=title, statement="<!--ZOJ_META:" + json.dumps(metadata, ensure_ascii=False) + "-->\n원래 본문" + (" 변경" if changed else ""),
        time_limit_ms=1000, memory_limit_mb=128, languages=["cpp17"], default_language="ko", translations={})
    contents = {"input.txt": b"1 2\n", "output.txt": b"3\n", "checker.cpp": b"int main(){return 0;}"}
    manifest = {"format": "zoj-problem", "version": 1, "problem": document,
        "files": [{"path": name, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()} for name, content in contents.items()]}
    with zipfile.ZipFile(path, "w") as package:
        for name, content in [("manifest.json", json.dumps(manifest, sort_keys=True).encode()), *contents.items()]:
            package.writestr(zipfile.ZipInfo(name, date_time=stamp), content)
    path.chmod(0o600)


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    data = tmp_path / "data"
    monkeypatch.setattr(settings, "data_dir", data)
    init_db()
    monkeypatch.setattr(tool.core_judge, "enabled", lambda: True)
    monkeypatch.setattr(tool.sso, "enabled", lambda: True)
    actor = {"account_id": ACTOR, "is_service_master": True, "suspended": False, "handle": "admin"}
    monkeypatch.setattr(tool.sso, "call", lambda action, body: deepcopy(actor))
    validations = []

    def validate(file):
        with zipfile.ZipFile(file) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        validations.append(manifest["problem"]["title"])
        return {"document": manifest["problem"], "judge": {"testcases": [{"index": 1, "input": "input.txt", "output": "output.txt",
            "input_sha": hashlib.sha256(b"1 2\n").hexdigest(), "answer_sha": hashlib.sha256(b"3\n").hexdigest()}],
            "resources": [{"name": "checker.cpp", "role": "checker", "path": "checker.cpp", "sha256": hashlib.sha256(b"int main(){return 0;}").hexdigest()}],
            "subtasks": [], "language_resource_limits": {"cpp17": {"time_limit_ms": 1000}}}}

    monkeypatch.setattr(tool.core_judge, "validate_package", validate)
    contests = []
    for contest_id, title, count in ((HEPC, "2026 HEPC", 2), (ZOAC, "2026 ZOAC", 1)):
        problems = []
        for index in range(count):
            problem_id = str(uuid4())
            package = tmp_path / (problem_id + ".zip")
            problem_title = title + " " + chr(65 + index)
            write_zip(package, problem_title)
            problems.append(dict(id=problem_id, title=problem_title, code=chr(65 + index), order=index + 1, source_revision=1,
                package_path=str(package), package_sha256=tool.digest(package), source_url=f"https://contest.zoj.kr/contests/{contest_id}/problems/{problem_id}",
                expected_languages=["cpp17"], expected_score_mode="icpc", expected_testcases=1))
        contests.append(dict(id=contest_id, title=title, ended_at="2026-01-01T00:00:00+00:00", is_public=True,
            source_url=f"https://contest.zoj.kr/contests/{contest_id}", expected_problem_count=count, problems=problems))
    contests[0]["workbooks"] = [dict(key="coss", title="2026 HEPC · COSS", source_ids=[p["id"] for p in contests[0]["problems"]]),
        dict(key="moss", title="2026 HEPC · MOSS", source_ids=[contests[0]["problems"][0]["id"]])]
    value = {"format": "zoj-contest-import-v1", "operator_account_id": ACTOR, "contests": contests}
    path = tmp_path / "manifest.json"

    def save():
        path.write_text(json.dumps(value, ensure_ascii=False))
        path.chmod(0o600)
        return path

    return save(), value, save, validations, actor


def rows(table):
    with connect() as db:
        return [dict(row) for row in db.execute("SELECT * FROM " + table)]


def test_dry_run_validates_every_package_without_database_or_archive_mutation(fixture):
    path, _, _, validations, _ = fixture
    with tool.prepare_import(path) as plan:
        result = tool.summary(plan)
    assert len(validations) == 3 and not result["applied"]
    assert rows("publications") == rows("workbooks") == []
    assert not list((settings.data_dir / "packages").iterdir())
    assert not (settings.data_dir / "backups").exists()


def test_atomic_apply_preserves_metadata_reviews_source_order_and_is_idempotent(fixture):
    path, value, save, validations, _ = fixture
    with tool.prepare_import(path) as plan:
        result = tool.apply_import(plan, plan["plan_sha256"])
    publications_rows = rows("publications")
    assert len(publications_rows) == 3 and len(rows("workbooks")) == 3
    assert len(rows("contest_import_audit")) == 1
    assert all(row["status"] == "approved" and row["reviewer_id"] == ACTOR and row["author_id"] == ACTOR for row in publications_rows)
    backup = Path(result["backup"])
    assert backup.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(backup) as old:
        assert old.execute("SELECT count(*) FROM publications").fetchone()[0] == 0
    for row in publications_rows:
        document = json.loads(row["document"])
        displayed = publications.parse_statement(document["statement"], lambda text: text)
        assert displayed["description"] == "원래 본문"
        assert displayed["input"] == "두 수" and displayed["examples"] == [{"input": "1 2\n", "output": "3\n", "note": ""}]
        assert displayed["note"] == "기존 노트"
        source = publications.view(row, full=True)["source"]
        assert source.startswith("[") and "https://contest.zoj.kr/contests/" in source
        assert json.loads(row["judge_spec"])["language_resource_limits"] == {"cpp17": {"time_limit_ms": 1000}}
    sets = rows("workbooks")
    coss = next(row for row in sets if row["title"].endswith("COSS"))
    moss = next(row for row in sets if row["title"].endswith("MOSS"))
    with connect() as db:
        coss_ids = [row[0] for row in db.execute("SELECT problem_id FROM workbook_problems WHERE workbook_id=? ORDER BY position", (coss["id"],))]
        moss_ids = [row[0] for row in db.execute("SELECT problem_id FROM workbook_problems WHERE workbook_id=? ORDER BY position", (moss["id"],))]
    assert moss_ids == coss_ids[:1] and len(coss_ids) == 2
    before = {table: rows(table) for table in ("publications", "workbooks", "workbook_problems", "contest_import_audit")}
    # Re-exporting identical content with different ZIP timestamps must not create another number.
    source = value["contests"][0]["problems"][0]
    write_zip(Path(source["package_path"]), source["title"], stamp=(2026, 2, 2, 2, 2, 2))
    source["package_sha256"] = tool.digest(Path(source["package_path"]))
    save()
    with tool.prepare_import(path) as again:
        repeated = tool.apply_import(again, again["plan_sha256"])
    assert repeated["backup"] is None and len(list((settings.data_dir / "backups").glob("*.sqlite3"))) == 1
    assert before == {table: rows(table) for table in before}
    assert len(validations) == 6


def test_changed_source_is_a_strict_conflict(fixture):
    path, value, save, _, _ = fixture
    with tool.prepare_import(path) as plan:
        tool.apply_import(plan, plan["plan_sha256"])
    before = rows("publications")
    problem = value["contests"][0]["problems"][0]
    write_zip(Path(problem["package_path"]), problem["title"], changed=True)
    problem["package_sha256"] = tool.digest(Path(problem["package_path"]))
    save()
    with pytest.raises(tool.ImportFailure, match="existing source"):
        with tool.prepare_import(path):
            pass
    assert rows("publications") == before


def test_review_failure_rolls_back_the_entire_batch_and_keeps_other_submissions(fixture, monkeypatch):
    path, _, _, _, _ = fixture
    with connect() as db:
        db.execute("""INSERT INTO publications(source_kind,source_id,source_revision,digest,author_id,author_name,title,document,judge_spec,status,requested_at)
            VALUES ('editor','unrelated',1,'unrelated','another','another','Other','{}','{}','approved',?)""", (now(),))
        db.execute("INSERT INTO submissions(id,problem_id,account_id,language,source_code,created_at,updated_at) VALUES ('old',1,'old','cpp17','private',?,?)", (now(), now()))
    before_pub, before_sub = rows("publications"), rows("submissions")
    original = publications.review_decision
    count = 0

    def failing(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise tool.ImportFailure("Injected review failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(publications, "review_decision", failing)
    with tool.prepare_import(path) as plan:
        with pytest.raises(tool.ImportFailure, match="Injected"):
            tool.apply_import(plan, plan["plan_sha256"])
    assert rows("publications") == before_pub and rows("submissions") == before_sub
    assert rows("workbooks") == []
    with connect() as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='contest_import_audit'").fetchone() is None


@pytest.mark.parametrize("change", ["private", "future", "wrong-contest", "wrong-count", "outside-url", "wrong-sha", "wrong-languages", "wrong-score", "wrong-cases"])
def test_invalid_source_metadata_stops_before_any_write(fixture, change):
    path, value, save, _, _ = fixture
    contest = value["contests"][0]
    problem = contest["problems"][0]
    if change == "private": contest["is_public"] = False
    if change == "future": contest["ended_at"] = "2099-01-01T00:00:00Z"
    if change == "wrong-contest": contest["id"] = str(uuid4())
    if change == "wrong-count": contest["expected_problem_count"] = 99
    if change == "outside-url": problem["source_url"] = "https://elsewhere.test/"
    if change == "wrong-sha": problem["package_sha256"] = "0" * 64
    if change == "wrong-languages": problem["expected_languages"] = ["python311"]
    if change == "wrong-score": problem["expected_score_mode"] = "ioi"
    if change == "wrong-cases": problem["expected_testcases"] = 99
    save()
    with pytest.raises(tool.ImportFailure):
        with tool.prepare_import(path):
            pass
    assert rows("publications") == rows("workbooks") == []


def test_operator_and_dry_run_hash_are_verified(fixture):
    path, _, _, _, actor = fixture
    actor["is_service_master"] = False
    with pytest.raises(tool.ImportFailure, match="service master"):
        with tool.prepare_import(path): pass
    actor["is_service_master"] = True
    with tool.prepare_import(path) as plan:
        with pytest.raises(tool.ImportFailure, match="plan SHA256"):
            tool.apply_import(plan, "0" * 64)
    assert rows("publications") == []


def test_only_matching_division_query_is_allowed_and_preserved_in_source(fixture):
    path, value, save, _, _ = fixture
    problem = value["contests"][0]["problems"][0]
    division = str(uuid4())
    original = problem["source_url"]
    problem.update(division_id=division, division_name="MOSS", source_url=original + "?divisionId=" + division)
    save()
    with tool.prepare_import(path) as plan:
        document = plan["groups"][0]["document"]
        assert "?divisionId=" + division in document["attribution"]["sources"]["ko"]
        assert "?divisionId=" not in document["statement"]
    for query in ("?divisionId=" + str(uuid4()), "?divisionId=" + division + "&extra=1", "?divisionId=" + division + "&divisionId=" + division):
        problem["source_url"] = original + query
        save()
        with pytest.raises(tool.ImportFailure):
            with tool.prepare_import(path): pass


def test_ioi_subtasks_and_explicit_language_adjustment_are_preserved(fixture, monkeypatch):
    path, value, save, _, _ = fixture
    problem = value["contests"][0]["problems"][0]
    problem["expected_score_mode"] = "ioi"
    save()
    validate = tool.core_judge.validate_package
    groups = [{"subtask_id": "full", "name": "전체", "points": 100, "testcase_orders": [1]}]

    def ioi(file):
        result = validate(file)
        if result["document"]["title"] == problem["title"]:
            result["judge"]["subtasks"] = deepcopy(groups)
            result["judge"]["language_resource_limits"]["cpp17"]["disable_auto_adjustment"] = True
        return result

    monkeypatch.setattr(tool.core_judge, "validate_package", ioi)
    with tool.prepare_import(path) as plan:
        tool.apply_import(plan, plan["plan_sha256"])
    row = next(row for row in rows("publications") if row["title"] == problem["title"])
    spec = json.loads(row["judge_spec"])
    assert spec["subtasks"] == groups
    assert spec["language_resource_limits"]["cpp17"]["disable_auto_adjustment"] is True
    assert publications.view(row)["score_mode"] == "ioi"
