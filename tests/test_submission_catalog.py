from copy import deepcopy
import json
import sqlite3
from uuid import uuid4

import pytest
from fastapi import HTTPException
from problems_service import rejudging, submissions
from problems_service.catalog_migration import protect_records, normalize_spec
from problems_service.db import SCHEMA, connect, now
from problems_service.judge_catalog import ACTIVE_LANGUAGES, CATALOG_ID, CATALOG_DIGEST
from problems_service.submission_catalog import current, metadata, wire
from test_rejudging import completed, parent
from test_revisions import problem
from test_management import setup


def test_every_active_profile_is_exact_and_unknown_provenance_is_legacy():
    for language in ACTIVE_LANGUAGES:
        row={"language":language,"language_catalog":CATALOG_ID,"language_catalog_digest":CATALOG_DIGEST}
        assert current(row) and not metadata(row)["legacy_language"]
        assert wire(language)["runtime_profile_id"]==CATALOG_ID+":"+language
    assert metadata({"language":"python313"})["rejudge_unavailable_reason"]=="legacy_submission_immutable"


def test_normalization_preserves_restrictions_and_explicit_limits():
    source={"document":{"languages":["cpp17","python313"]},"judge":{"language_resource_limits":{"python313":{"time_limit_ms":777,"disable_auto_adjustment":True}},"resources":[{"name":"check.cpp","role":"checker"}]}}
    original=deepcopy(source)
    normalized=normalize_spec(source)
    assert source==original
    assert normalize_spec(normalized)==normalized
    assert normalized["document"]["languages"]==["cpp17","python313"]
    assert normalized["judge"]["language_resource_limits"]==original["judge"]["language_resource_limits"]
    checker=normalized["judge"]["resources"][0]
    assert checker["source_language"]=="cpp17" and checker["runtime_profile_id"]==CATALOG_ID+":cpp17"


@pytest.mark.parametrize('language,expected', [('python3','python311'),('python313','python313'),
                                            ('c17','c17'),('java17','java17')])
def test_checker_alias_migration_preserves_distinct_explicit_versions(language,expected):
    original={"document":{"languages":[language]},"judge":{"resources":[
        {"role":"checker","name":"checker.py","source_language":language}]}}
    source=deepcopy(original)
    migrated=normalize_spec(source)
    assert source==original
    checker=migrated['judge']['resources'][0]
    assert checker['source_language']==expected
    assert checker['runtime_profile_id']==CATALOG_ID+':'+expected
    assert migrated['document']['languages']==[expected]
    assert normalize_spec(migrated)==migrated


def test_boot_migrates_legacy_checker_without_touching_revision_or_receipt(problem):
    from problems_service import revisions
    from problems_service.db import init_db
    _,validated,_=problem
    document=deepcopy(validated['document']);document['languages']=['python3','python313']
    judge=deepcopy(validated['judge']);judge['resources'][0]['source_language']='python3'
    with connect() as db:
        db.execute('UPDATE publications SET document=?,judge_spec=? WHERE id=1',
                   (json.dumps(document),json.dumps(judge)))
        first=revisions.ensure_current_revision(db,1)
        db.execute("INSERT INTO submissions(id,problem_id,account_id,language,source_code,status,created_at,updated_at,language_catalog,language_catalog_digest,problem_revision_id) VALUES('legacy-checker',1,'a','python3','print(7)','accepted','t','t','legacy-v1',NULL,?)",(first['id'],))
        old_receipt=dict(db.execute("SELECT * FROM submissions WHERE id='legacy-checker'").fetchone())
    init_db()
    init_db()
    with connect() as db:
        publication=dict(db.execute('SELECT * FROM publications WHERE id=1').fetchone())
        assert publication['revision_number']==2
        assert json.loads(publication['document'])['languages']==['python311','python313']
        checker=json.loads(publication['judge_spec'])['resources'][0]
        assert checker['source_language']=='python311'
        assert checker['runtime_profile_id']==CATALOG_ID+':python311'
        assert dict(db.execute('SELECT * FROM problem_revisions WHERE id=?',(first['id'],)).fetchone())==first
        assert dict(db.execute("SELECT * FROM submissions WHERE id='legacy-checker'").fetchone())==old_receipt


def test_old_receipt_cannot_be_changed_even_by_raw_sql():
    db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
    db.executescript(SCHEMA)
    db.execute("INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,title,document,judge_spec,status,requested_at) VALUES(1,'editor','x',1,'d','a','a','x','{}','{}','approved','t')")
    db.execute("INSERT INTO submissions(id,problem_id,account_id,language,source_code,status,created_at,updated_at,language_catalog,language_catalog_digest) VALUES('old',1,'a','python313','print(7)','accepted','t','t','legacy-v1',NULL)")
    before=dict(db.execute("SELECT * FROM submissions").fetchone())
    protect_records(db)
    with pytest.raises(sqlite3.IntegrityError,match='legacy_submission_immutable'):
        db.execute("UPDATE submissions SET status='waiting' WHERE id='old'")
    with pytest.raises(sqlite3.IntegrityError,match='legacy_submission_immutable'):
        db.execute("UPDATE submissions SET language_catalog=?,language_catalog_digest=? WHERE id='old'",(CATALOG_ID,CATALOG_DIGEST))
    assert dict(db.execute("SELECT * FROM submissions").fetchone())==before


def test_partial_nullable_catalog_is_unknown_and_frozen():
    db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
    db.executescript('''CREATE TABLE submissions(id TEXT PRIMARY KEY,status TEXT,language_catalog TEXT,language_catalog_digest TEXT);
        CREATE TABLE rejudge_items(status TEXT,finished_at TEXT,submission_id TEXT,request_id TEXT);
        CREATE TABLE rejudge_requests(id TEXT,status TEXT);''')
    db.execute("INSERT INTO submissions VALUES('partial','accepted',NULL,?)",(CATALOG_DIGEST,))
    protect_records(db)
    with pytest.raises(sqlite3.IntegrityError,match='legacy_submission_immutable'):
        db.execute("UPDATE submissions SET status='waiting' WHERE id='partial'")


def test_manual_and_already_queued_rejudge_skip_frozen_legacy(completed):
    identifier,old,batches,target=completed
    with connect() as db:
        request=rejudging.enqueue(db,1,expected_revision=2,actor='manager',reason='r')
        db.execute("UPDATE submissions SET language_catalog='legacy-v1',language_catalog_digest=NULL WHERE id=?",(identifier,))
    frozen=parent(identifier)
    assert rejudging.process_one()
    assert parent(identifier)==frozen
    with connect() as db:
        assert rejudging.receipt(db,request)['skipped']==1
        with pytest.raises(HTTPException) as error:
            rejudging.enqueue(db,1,expected_revision=2,actor='other',reason='r')
        assert error.value.status_code==409
        assert error.value.detail['code']=='legacy_submission_immutable'
    assert not submissions.lease_job()


@pytest.mark.parametrize("filename", ["checker.cxx", "checker.c++", "checker.CPP", "checker.CXX", "checker.C++"])
def test_legacy_cpp_checker_suffixes_preserve_explicit_version(filename):
    from problems_service.package_changes import inferred_source_language
    source={"document":{"languages":["cpp17"]},"judge":{"resources":[{"role":"checker","name":filename}]}}
    assert normalize_spec(source)['judge']['resources'][0]['source_language']=='cpp17'
    source['judge']['resources'][0]['source_language']='cpp23'
    assert normalize_spec(source)['judge']['resources'][0]['runtime_profile_id']==CATALOG_ID+':cpp23'
    assert inferred_source_language(filename)=='cpp17'
    source['judge']['resources'][0]={'role':'checker','name':'checker.unknown'}
    with pytest.raises(ValueError):normalize_spec(source)
