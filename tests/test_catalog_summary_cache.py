import json
from types import SimpleNamespace

from problems_service import publications as pub, revisions
from problems_service.config import settings
from problems_service.db import connect, init_db


def test_warm_catalog_reads_no_packages_and_keeps_scores_live(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(pub, "configured_judge", lambda: True)
    init_db()
    digest = "a" * 64
    archive = pub.archive_path(digest)
    archive.touch()
    document = {"title": "문제", "statement": "private-statement", "languages": ["cpp17"],
                "default_language": "ko", "time_limit_ms": 1000, "memory_limit_mb": 128}
    judge = {"testcases": [{"input": "private-input"}], "resources": [{"role": "checker"}],
             "subtasks": [], "language_resource_limits": {}}
    with connect() as db:
        db.execute("""INSERT INTO publications(source_kind,source_id,source_revision,digest,author_id,author_name,
                   title,document,judge_spec,status,requested_at) VALUES ('editor','one',1,?,'writer','author',
                   '문제',?,?,'approved','now')""", (digest, json.dumps(document), json.dumps(judge)))
        revision = revisions.ensure_current_revision(db, 1)
    sql = []

    def load(account):
        sql.clear()
        with connect() as db:
            db.set_trace_callback(sql.append)
            items = pub.catalog(db, viewer=SimpleNamespace(account_id=account) if account else None)["items"]
            assert len(items) == 1
            assert "private-" not in json.dumps(items)
            return items[0]

    initial = load(None)
    assert initial["judging_enabled"] and initial["submission_count"] == 0
    assert sum("document,judge_spec" in q for q in sql) == 1
    assert load(None) == initial
    assert not any("document" in q or "judge_spec" in q or "p.*" in q for q in sql)
    with connect() as db:
        db.execute("""INSERT INTO submissions(id,problem_id,account_id,language,source_code,status,
            created_at,updated_at,problem_revision_id) VALUES ('s',1,'a','cpp17','','accepted','now','now',?)""",
                   (revision["id"],))
    assert load("a")["my_status"] == "accepted"
    assert load("b")["my_status"] == "unsubmitted"
    guest = load(None)
    assert guest["my_status"] is None and guest["acceptance_rate"] == 100
    archive.unlink()
    assert not load(None)["judging_enabled"]
    archive.touch()
    with connect() as db:
        revisions.update_statement(db, 1, expected_revision=1, actor="admin", reason="translation",
                                   changes={"translations": {"en": {"statement": "updated"}}})
    assert load(None)["statement_languages"] == ["ko", "en"]
    assert sum("document,judge_spec" in q for q in sql) == 1
    with connect() as db:
        document["time_limit_ms"] = 2200
        judge["resources"].append({"role": "interactor"})
        judge["subtasks"] = [{"points": 15}]
        revisions.replace_validated_package(db, 1, expected_revision=2, actor="admin", reason="limits",
                                            validated={"document": document, "judge": judge}, digest=digest)
    changed = load(None)
    assert changed["revision"] == 3 and changed["time_limit_ms"] == 2200
    assert changed["interactive"] and changed["max_score"] == 15 and changed["score_mode"] == "ioi"
    assert load(None) == changed
    assert not any("document" in q for q in sql)
