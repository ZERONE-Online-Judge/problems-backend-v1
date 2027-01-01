"""Source access, global numbering and per-user catalog state boundaries."""
import concurrent.futures
import hashlib
import json
import sqlite3
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
import pytest

from problems_service import auth, judge_status, revisions, submission_sharing, submissions
from problems_service.config import settings
from problems_service.db import connect, init_db, now
from problems_service.main import app
from test_revisions import problem


@pytest.fixture
def sharing(problem, monkeypatch):
    users = {
        key: auth.ProblemsUser(account_id=key,handle=key)
        for key in ('author','reader','other','manager','content_manager')
    }
    users['manager'] = users['manager'].model_copy(update={
        'can_access_admin':True,'permissions':['problems.judge.view']})
    users['content_manager'] = users['content_manager'].model_copy(update={
        'can_access_admin':True,'permissions':['problems.content.view']})
    def identify(request: Request):
        value = users.get(request.headers.get('authorization','').removeprefix('Bearer '))
        if value is None:
            raise HTTPException(401,'로그인이 필요합니다.')
        return value
    def optional(request: Request):
        return identify(request) if request.headers.get('authorization') else None
    monkeypatch.setitem(app.dependency_overrides,auth.require_problems_user,identify)
    monkeypatch.setitem(app.dependency_overrides,auth.optional_problems_user,optional)
    monkeypatch.setitem(app.dependency_overrides,auth.fetch_identity,identify)
    monkeypatch.setattr(judge_status,'snapshot',lambda:None)
    return TestClient(app),users


def headers(user):
    return {'Authorization':'Bearer '+user}


def create(browser, user='author', *, public=False, problem_id=1, source='print("private-source-marker")'):
    response = browser.post(f'/api/problems/{problem_id}/submissions',headers=headers(user),json={
        'language':'python311','source_code':source,'code_public':public})
    assert response.status_code==202,response.text
    return response.json()


def finish(identifier, status='accepted', score=100):
    with connect() as db:
        db.execute('UPDATE submissions SET status=?,score=?,updated_at=? WHERE id=?',
                   (status,score,now(),identifier))


def another_problem(identifier=2):
    with connect() as db:
        row = dict(db.execute('SELECT * FROM publications WHERE id=1').fetchone())
        row.update(id=identifier,source_id='fixture-'+str(identifier),current_revision_id=None,
                   revision_number=None,revision_created_at=None)
        columns = ','.join(row)
        db.execute(f'INSERT INTO publications({columns}) VALUES({",".join("?" for _ in row)})',tuple(row.values()))


def test_private_by_default_and_boolean_option_is_explicit(sharing):
    browser,_ = sharing
    result = browser.post('/api/problems/1/submissions',headers=headers('author'),json={
        'language':'python311','source_code':'print(1)'})
    assert result.status_code==202
    assert result.json()['code_public'] is False and result.json()['submission_number']==1
    assert result.json()['can_view_source'] is True and result.json()['source_access_reason']=='owner'
    for value in ('true','false',1,None,[]):
        rejected = browser.post('/api/problems/1/submissions',headers=headers('author'),json={
            'language':'python311','source_code':'print(1)','code_public':value})
        assert rejected.status_code==422
    public = create(browser,public=True)
    assert public['code_public'] is True and public['submission_number']==2


def test_owner_can_change_one_submission_without_changing_the_receipt(sharing):
    browser, _ = sharing
    item = create(browser)
    other = create(browser)
    finish(item["id"], "wrong_answer", 0)
    finish(create(browser, "reader")["id"])
    path = "/api/submissions/" + item["id"]

    def change(public, conditional):
        response = browser.put(path + "/sharing", headers=headers("author"), json={
            "code_public": public, "code_public_only_when_accepted": conditional,
        })
        assert response.status_code == 200
        assert response.json() == {
            "code_public": public or conditional, "code_public_only_when_accepted": conditional,
        }

    def receipt():
        with connect() as db:
            return dict(db.execute("SELECT * FROM submissions WHERE id=?", (item["id"],)).fetchone())

    original = receipt()
    change(True, False)
    assert browser.get(path, headers=headers("reader")).status_code == 200
    assert browser.get(path, headers=headers("other")).status_code == 403
    assert browser.get("/api/submissions/" + other["id"], headers=headers("reader")).status_code == 403
    change(False, True)
    assert receipt() == original
    assert browser.get(path, headers=headers("reader")).status_code == 403
    with connect() as db:
        row = db.execute("SELECT * FROM submission_sharing WHERE submission_id=?", (item["id"],)).fetchone()
        assert (row["code_public"], row["code_public_only_when_accepted"]) == (0, 1)
        assert row["submission_number"] == item["submission_number"]
    finish(item["id"])
    assert browser.get(path, headers=headers("reader")).status_code == 200
    assert browser.get(path, headers=headers("other")).status_code == 403
    change(False, False)
    change(False, False)
    assert browser.get(path, headers=headers("reader")).status_code == 403
    for feed in ("/api/submissions", "/api/problems/1/submissions?scope=mine", "/api/public/submissions"):
        records = browser.get(feed, headers=headers("author")).json()["items"]
        saved = next(record for record in records if record["id"] == item["id"])
        assert saved["is_own"] and not saved["code_public"] and not saved["code_public_only_when_accepted"]


def test_sharing_write_requires_owner_and_explicit_booleans(sharing):
    browser, _ = sharing
    item = create(browser)
    path = "/api/submissions/" + item["id"] + "/sharing"
    body = {"code_public": True, "code_public_only_when_accepted": False}
    assert browser.put(path, json=body).status_code == 401
    for who in ("reader", "manager", "content_manager"):
        assert browser.put(path, headers=headers(who), json=body).status_code == 404
    assert browser.put("/api/submissions/missing/sharing", headers=headers("author"), json=body).status_code == 404
    for invalid in ({}, {"code_public": True}, {**body, "code_public": "false"},
                    {**body, "code_public_only_when_accepted": 1}, {**body, "source_code": "replacement"}):
        assert browser.put(path, headers=headers("author"), json=invalid).status_code == 422
    detail = browser.get("/api/submissions/" + item["id"], headers=headers("author")).json()
    assert not detail["code_public"] and "private-source-marker" in detail["source_code"]


def test_public_code_needs_a_solved_requester_and_private_code_remains_private(sharing):
    browser,_ = sharing
    public = create(browser,public=True)
    private = create(browser)
    assert browser.get('/api/submissions/'+public['id']).status_code==401
    for identifier in (public['id'],private['id']):
        blocked = browser.get('/api/submissions/'+identifier,headers=headers('reader'))
        assert blocked.status_code==403 and 'private-source-marker' not in blocked.text
        assert 'no-store' in blocked.headers['cache-control']
    own = browser.get('/api/submissions/'+private['id'],headers=headers('author'))
    assert own.status_code==200 and own.json()['source_access_reason']=='owner'
    assert 'private-source-marker' in own.json()['source_code']
    solved = create(browser,'reader')
    finish(solved['id'])
    shared = browser.get('/api/submissions/'+public['id'],headers=headers('reader'))
    assert shared.status_code==200 and shared.json()['source_access_reason']=='public'
    assert shared.json()['can_view_source'] is True and shared.json()['is_own'] is False
    assert shared.json()['previous_results']==[] and shared.json()['message'] is None
    assert browser.get('/api/submissions/'+private['id'],headers=headers('reader')).status_code==403
    assert browser.get('/api/submissions/'+'0'*32,headers=headers('reader')).status_code==404


def test_winning_another_problem_or_partial_or_untrusted_result_does_not_unlock(sharing):
    browser,_ = sharing
    public = create(browser,public=True)
    another_problem()
    other = create(browser,'reader',problem_id=2)
    finish(other['id'])
    attempt = create(browser,'reader')
    for status,score in (('wrong_answer',80),('system_error',100),('compile_error',100),('judging',100)):
        finish(attempt['id'],status,score)
        assert browser.get('/api/submissions/'+public['id'],headers=headers('reader')).status_code==403
    # IOI full score may coexist with an unscored testcase's non-AC verdict.
    finish(attempt['id'],'wrong_answer',100)
    assert browser.get('/api/submissions/'+public['id'],headers=headers('reader')).status_code==200


def test_source_access_uses_pinned_revision_points_not_current_problem_points(sharing):
    browser,_ = sharing
    public = create(browser,public=True)
    solved = create(browser,'reader')
    finish(solved['id'],'wrong_answer',100)
    with connect() as db:
        before = revisions.ensure_current_revision(db,1)
        spec = json.loads(before['judge_spec'])
        spec['subtasks'][0]['points']=200
        revisions._publish(db,dict(db.execute('SELECT * FROM publications WHERE id=1').fetchone()),before,
            title=before['title'],document=json.loads(before['document']),judge_spec=spec,digest=before['digest'],
            asset_digest=before['asset_digest'],actor='manager',reason='Fixture scoring revision',source={})
    assert browser.get('/api/submissions/'+public['id'],headers=headers('reader')).status_code==200
    item = browser.get('/api/problems/1',headers=headers('reader')).json()
    assert item['my_status']=='accepted' and item['my_score']==100 and item['my_score_max']==100 and item['max_score']==200
    assert browser.get('/api/submissions/'+solved['id'], headers=headers('reader')).json()['max_score'] == 100


def test_only_explicit_live_judge_view_management_permission_bypasses_code_privacy(sharing,monkeypatch):
    browser,_ = sharing
    private = create(browser)
    allowed = browser.get('/api/submissions/'+private['id'],headers=headers('manager'))
    assert allowed.status_code==200 and allowed.json()['source_access_reason']=='operator'
    assert browser.get('/api/submissions/'+private['id'],headers=headers('content_manager')).status_code==403
    # Exercise actual token introspection so a revoked grant cannot survive a
    # previously successful request or a caller-supplied identity header.
    monkeypatch.delitem(app.dependency_overrides,auth.require_problems_user)
    monkeypatch.delitem(app.dependency_overrides,auth.fetch_identity)
    monkeypatch.setattr(auth.sso,'enabled',lambda:True)
    grants = ['problems.judge.view']
    calls = []
    def identity(action,body):
        if action == 'operator-badges':
            assert body == {}
            return {'badges': {'manager': 'manager'}}
        calls.append((action,body))
        return {'account_id':'manager','handle':'manager','can_access_admin':True,
                'permissions':list(grants),'is_service_master':True}
    monkeypatch.setattr(auth.sso,'call',identity)
    assert browser.get('/api/submissions/'+private['id'],headers=headers('manager')).status_code==200
    grants.clear()
    denied = browser.get('/api/submissions/'+private['id'],headers={**headers('manager'),
        'X-Core-Admin-Actor':'manager','X-Core-Admin-Session':'forged','X-Permissions':'problems.judge.view'})
    assert denied.status_code==403
    assert len(calls)==2 and all(action=='access-token/introspect'for action,_ in calls)


def test_operator_marks_require_current_account_and_handle(sharing, monkeypatch):
    from problems_service import operator_badges

    browser, _ = sharing
    create(browser, public=True)
    monkeypatch.setattr(operator_badges, "_operators", lambda: {"author": "author"})
    for url in ["/api/public/submissions", "/api/submissions", "/api/problems/1/submissions"]:
        item = browser.get(url, headers=headers("author")).json()["items"][0]
        assert item["service_admin"] is True
        assert "account_id" not in item
    monkeypatch.setattr(operator_badges, "_operators", lambda: {"other": "author"})
    item = browser.get("/api/public/submissions").json()["items"][0]
    assert "service_admin" not in item


def test_problem_feeds_are_scoped_paginated_and_never_contain_source(sharing):
    browser,_ = sharing
    another_problem()
    a = create(browser,public=True)
    b = create(browser,'reader')
    c = create(browser)
    create(browser,'other',problem_id=2)
    guest = browser.get('/api/problems/1/submissions')
    assert guest.status_code == 200 and guest.json()['total'] == 3
    assert guest.headers['cache-control'] == 'private, no-store'
    for row in guest.json()['items']:
        assert not row['can_view_source'] and not row['is_own']
        assert row['source_access_reason'] == 'sign_in_required'
    assert browser.get('/api/problems/1/submissions?scope=mine').status_code == 401
    assert browser.get('/api/submissions/' + a['id']).status_code == 401
    assert browser.get('/api/submissions').status_code == 401
    assert browser.post('/api/problems/1/submissions',json={'language':'python311','source_code':'print(1)'}).status_code == 401
    with connect() as db:
        db.execute("UPDATE publications SET status='pending' WHERE id=2")
    assert browser.get('/api/problems/2/submissions?scope=all').status_code == 404
    all_rows = browser.get('/api/problems/1/submissions?scope=all&limit=2',headers=headers('reader'))
    assert all_rows.status_code==200,all_rows.text
    assert all_rows.json()['total']==3
    items = all_rows.json()['items']
    assert [row['submission_number']for row in items]==[3,2]
    assert [row['is_own']for row in items]==[False,True]
    assert all(row['problem_id']=='1'for row in items)
    assert items[1]['can_view_source'] is True
    remaining = browser.get('/api/problems/1/submissions?offset=2&limit=2',headers=headers('reader')).json()
    assert [row['id']for row in remaining['items']]==[a['id']]
    assert remaining['items'][0]['source_access_reason']=='solve_required'
    mine = browser.get('/api/problems/1/submissions?scope=mine',headers=headers('reader')).json()
    assert [row['id']for row in mine['items']]==[b['id']]
    assert browser.get('/api/problems/1/submissions?scope=mine&handle=author',headers=headers('reader')).json()['total']==0
    filtered = browser.get('/api/problems/1/submissions?handle=author&language=python311&status=waiting',headers=headers('reader')).json()
    assert {row['id']for row in filtered['items']}=={a['id'],c['id']}
    for response in (guest,all_rows,browser.get('/api/submissions',headers=headers('reader')),browser.get('/api/public/submissions')):
        assert 'source_code' not in response.text and 'private-source-marker' not in response.text
        assert 'account_id' not in response.text and 'testcase_results' not in response.text
    assert 'private, no-store'==all_rows.headers['cache-control']
    for suffix in ('scope=invalid','offset=-1','limit=101','status=anything','language=anything'):
        assert browser.get('/api/problems/1/submissions?'+suffix,headers=headers('reader')).status_code==422


def test_public_feed_has_source_availability_but_never_the_source(sharing):
    browser,_ = sharing
    public = create(browser,public=True)
    own = create(browser,'reader')
    finish(own['id'])
    anonymous = browser.get('/api/public/submissions').json()['items']
    assert all(row['can_view_source'] is False and row['source_access_reason']=='sign_in_required'for row in anonymous)
    signed = browser.get('/api/public/submissions',headers=headers('reader'))
    shared = next(row for row in signed.json()['items']if row['id']==public['id'])
    assert shared['code_public'] and shared['can_view_source'] and not shared['is_own']
    assert 'source_code' not in signed.text and 'private-source-marker' not in signed.text
    assert signed.headers['cache-control']=='private, no-store'


def test_catalog_progress_is_per_account_and_pending_does_not_look_wrong(sharing):
    browser,_ = sharing
    assert browser.get('/api/problems/1').json()['my_status'] is None
    assert browser.get('/api/problems/1',headers=headers('invalid-token')).status_code==401
    assert browser.get('/api/problems/1',headers=headers('author')).json()['my_status']=='unsubmitted'
    attempt = create(browser)
    assert browser.get('/api/problems/1',headers=headers('author')).json()['my_status']=='pending'
    finish(attempt['id'],'wrong_answer',70)
    own = browser.get('/api/problems/1',headers=headers('author'))
    assert own.json()['my_status']=='wrong_answer' and own.json()['my_score']==70
    assert own.headers['cache-control']=='private, no-store'
    other = browser.get('/api/problems/1',headers=headers('reader'))
    assert other.json()['my_status']=='unsubmitted' and other.json()['my_score'] is None
    listed = browser.get('/api/problems',headers=headers('author')).json()['items'][0]
    discovered = browser.get('/api/discovery',headers=headers('author')).json()['latest_problems'][0]
    assert listed['my_status']==discovered['my_status']=='wrong_answer'
    finish(attempt['id'])
    assert browser.get('/api/problems/1',headers=headers('author')).json()['has_solved'] is True
    assert browser.get('/api/problems/1').json()['my_status'] is None


def test_concurrent_submissions_get_one_contiguous_sequence_across_problems(sharing):
    _,_users = sharing
    another_problem()
    def one(index):
        with connect() as db:
            return submissions.submit(1 if index%2 else 2,submissions.Source(language='python311',source_code='print(1)'),db,
                auth.ProblemsUser(account_id=str(uuid4()),handle='concurrent'))
    with concurrent.futures.ThreadPoolExecutor(max_workers=8)as pool:
        rows = list(pool.map(one,range(32)))
    assert sorted(row['submission_number'] for row in rows) == list(range(1, 33))
    with connect() as db:
        assert db.execute('SELECT COUNT(*) FROM submissions').fetchone()[0]==32
        assert db.execute('SELECT COUNT(*) FROM submission_sharing').fetchone()[0]==32


def test_number_is_not_recycled_after_deletion_or_restart(sharing):
    browser,_ = sharing
    first,second = create(browser),create(browser)
    with connect() as db:
        db.execute('DELETE FROM submissions WHERE id=?',(second['id'],))
    init_db()
    third = create(browser)
    assert [first['submission_number'],second['submission_number'],third['submission_number']]==[1,2,3]
    with connect() as db:
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            db.execute('UPDATE submission_sharing SET submission_number=20 WHERE submission_id=?',(first['id'],))
        with pytest.raises(sqlite3.IntegrityError,match='cannot move'):
            db.execute('UPDATE submissions SET id=? WHERE id=?',(uuid4().hex,first['id']))
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            db.execute('UPDATE submission_sharing SET rowid=15 WHERE submission_id=?',(first['id'],))


def test_metadata_backfill_is_deterministic_private_and_preserves_legacy_receipts(sharing):
    _,_users = sharing
    another_problem()
    stamp = '2026-11-01T00:00:00+00:00'
    with connect() as db:
        revisions.ensure_current_revision(db,1)
        revisions.ensure_current_revision(db,2)
        db.execute('DROP TRIGGER assign_problem_submission_number')
        db.execute('DROP TRIGGER submission_sharing_identity_insert')
        db.execute('DROP TRIGGER submission_sharing_number_immutable')
        db.execute('DROP TABLE submission_sharing')
        for identifier,pid in [('c'*32,1),('a'*32,1),('b'*32,2)]:
            revision = db.execute('SELECT current_revision_id FROM publications WHERE id=?',(pid,)).fetchone()[0]
            db.execute('''INSERT INTO submissions(id,problem_id,account_id,language,source_code,status,
                language_catalog,language_catalog_digest,created_at,updated_at,problem_revision_id)
                VALUES(?,?,?,'cpp17','legacy-source','accepted','legacy-v1',NULL,?,?,?)''',
                (identifier,pid,'historic',stamp,stamp,revision))
        before = [dict(row)for row in db.execute('SELECT * FROM submissions ORDER BY id')]
    init_db()
    init_db()
    with connect() as db:
        assert [dict(row)for row in db.execute('SELECT * FROM submissions ORDER BY id')]==before
        values = [tuple(row)for row in db.execute('SELECT submission_id,problem_id,submission_number,code_public FROM submission_sharing ORDER BY problem_id,submission_number')]
        assert values==[('c'*32,1,1,0),('a'*32,1,2,0),('b'*32,2,3,0)]
        with pytest.raises(sqlite3.IntegrityError,match='legacy_submission_immutable'):
            db.execute("UPDATE submissions SET source_code='changed' WHERE id=?",('a'*32,))


def test_submission_number_filters_accept_human_numbers_without_replacing_internal_ids(sharing):
    browser,_ = sharing
    another_problem()
    first = create(browser)
    second = create(browser,'reader')
    other = create(browser,'other',problem_id=2)
    human = browser.get('/api/public/submissions?submission_id=1').json()
    assert [row['id'] for row in human['items']] == [first['id']]
    assert browser.get('/api/public/submissions?submission_number=1&problem_id=2').json()['total'] == 0
    assert browser.get('/api/problems/2/submissions?submission_number=1').json()['total'] == 0
    assert browser.get('/api/public/submissions?submission_id=3').json()['items'][0]['id'] == other['id']
    assert browser.get('/api/problems/2/submissions').json()['items'][0]['submission_number'] == 3
    scoped = browser.get('/api/public/submissions?submission_number=1&problem_id=1').json()
    assert [row['id']for row in scoped['items']]==[first['id']]
    internal = browser.get('/api/public/submissions?submission_id='+second['id']).json()
    assert [row['id']for row in internal['items']]==[second['id']]
    scoped_private = browser.get('/api/problems/1/submissions?submission_number=2',headers=headers('reader')).json()
    assert [row['id']for row in scoped_private['items']]==[second['id']]
    assert browser.get('/api/public/submissions?submission_id=0').status_code==422
    for query in ('submission_id=9223372036854775808','submission_id=99999999999999999999',
                  'submission_number=9223372036854775808','submission_id=1&submission_number=2'):
        assert browser.get('/api/public/submissions?'+query).status_code==422


def test_an_unversioned_partial_verdict_cannot_borrow_the_current_full_score(sharing):
    browser,_ = sharing
    public = create(browser,public=True)
    unknown = create(browser,'reader')
    finish(unknown['id'],'wrong_answer',100)
    with connect() as db:
        db.execute('UPDATE submissions SET problem_revision_id=NULL WHERE id=?',(unknown['id'],))
    assert browser.get('/api/submissions/'+public['id'],headers=headers('reader')).status_code==403
    # A stored AC itself is trusted even if a historical revision is unknown.
    finish(unknown['id'],'accepted',None)
    assert browser.get('/api/submissions/'+public['id'],headers=headers('reader')).status_code==200


def test_upgrade_problem_local_numbers_preserves_sources_receipts_and_sharing(sharing):
    browser, _ = sharing
    another_problem()
    first = create(browser, problem_id=2, public=True)
    second = create(browser, problem_id=1)
    third = create(browser, problem_id=2)
    with connect() as db:
        # Simulate existing per-problem numbers, including two different #1s.
        db.execute("DROP TRIGGER assign_problem_submission_number")
        db.execute("DROP TABLE submission_sharing")
        db.execute("""CREATE TABLE submission_sharing (
            submission_id TEXT PRIMARY KEY REFERENCES submissions(id) ON DELETE CASCADE,
            problem_id INTEGER NOT NULL REFERENCES publications(id),
            submission_number INTEGER NOT NULL, code_public INTEGER NOT NULL DEFAULT 0,
            code_public_only_when_accepted INTEGER NOT NULL DEFAULT 0,
            UNIQUE(problem_id, submission_number))""")
        db.execute("CREATE TABLE problem_submission_counters(problem_id INTEGER PRIMARY KEY,next_number INTEGER)")
        db.executemany("INSERT INTO submission_sharing VALUES(?,?,?,?,?)", [
            (first["id"], 2, 1, 1, 0), (second["id"], 1, 1, 0, 1), (third["id"], 2, 2, 0, 0)])
        db.execute("UPDATE submissions SET created_at='2026-10-02T12:00:00+00:00'")
        db.execute("UPDATE submissions SET created_at='2026-10-01T12:00:00+00:00' WHERE id=?", (second["id"],))
        original = [tuple(r) for r in db.execute("SELECT * FROM submissions ORDER BY id")]
    init_db()
    init_db()
    with connect() as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert [tuple(r) for r in db.execute("SELECT * FROM submissions ORDER BY id")] == original
        assert [tuple(r) for r in db.execute("SELECT * FROM submission_sharing ORDER BY submission_number")] == [
            (second["id"], 1, 1, 0, 1), (first["id"], 2, 2, 1, 0), (third["id"], 2, 3, 0, 0)]
    fourth = create(browser)
    assert fourth["submission_number"] == 4
    finish(third["id"])
    for path, expected in (
        ("/api/public/submissions", [4, 3, 2, 1]),
        ("/api/submissions", [4, 3, 2, 1]),
        ("/api/problems/1/submissions", [4, 1]),
        ("/api/problems/2/submissions", [3, 2]),
    ):
        rows = browser.get(path, headers=headers("author")).json()["items"]
        assert [row["submission_number"] for row in rows] == expected
    assert browser.get("/api/submissions/" + first["id"], headers=headers("author")).json()["submission_number"] == 2


def test_rejudge_from_status_requires_authority_and_archives_only_selected_receipt(sharing):
    from problems_service import rejudging

    browser, users = sharing
    users['staff'] = users['manager'].model_copy(update={
        'account_id': 'staff', 'permissions': ['problems.rejudge']})
    first, second = create(browser)['id'], create(browser)['id']
    finish(first, "wrong_answer", 0)
    finish(second)
    path = f'/api/submissions/{first}/rejudge'

    def item(user, feed='/api/public/submissions'):
        result = browser.get(feed, headers=headers(user) if user else {})
        assert 'private-source-marker' not in result.text
        return next(entry for entry in result.json()['items'] if entry['id'] == first)

    for feed in ('/api/public/submissions', '/api/problems/1/submissions'):
        for user in (None, 'manager', 'author'):
            assert 'rejudge' not in item(user, feed)
        row = item('staff', feed)
        assert row['rejudge'] == {'revision': 1, 'pending': False, 'available': True}
    body = dict(expected_revision=1, expected_updated_at=row['updated_at'], reason='  테스트 오류 수정  ')
    assert browser.post(path, json=body).status_code == 401
    for user in ('manager', 'author', 'reader'):
        assert browser.post(path, headers=headers(user), json=body).status_code == 403

    def submit(**changes):
        return browser.post(path, headers=headers('staff'), json=dict(body, **changes))

    assert submit(reason="  ").status_code == 422
    assert submit(actor='other').status_code == 422
    assert submit(expected_revision=2).status_code == 409
    assert submit(expected_updated_at='stale').status_code == 409
    response = submit()
    assert response.status_code == 202, response.text
    assert response.json()['submission_id'] == first
    assert submit().status_code == 409
    assert item('staff')['rejudge'] == {'revision': 1, 'pending': True, 'available': False}
    rejudging.process_one()
    with connect() as db:
        assert tuple(db.execute('SELECT actor,reason FROM rejudge_requests').fetchone()) == ('staff', '테스트 오류 수정')
        assert dict(db.execute('SELECT id,status FROM submissions')) == {first: 'waiting', second: 'accepted'}
        archived = db.execute('SELECT submission_id,receipt FROM submission_attempts').fetchall()
        assert len(archived) == 1 and archived[0]['submission_id'] == first
        assert json.loads(archived[0]['receipt'])['status'] == 'wrong_answer'


@pytest.mark.parametrize("scope,expected", [
    ({"language": "python311"}, {"python311"}),
    ({"language_family": "python"}, {"python311", "pypy3"}),
])
def test_bulk_rejudge_limits_preview_and_execution_to_requested_languages(sharing, scope, expected):
    browser, users = sharing
    users["staff"] = users["manager"].model_copy(update={"permissions": ["problems.rejudge"]})
    staff = headers("staff")
    url = "/api/problems/1/rejudge"

    def preview(**params):
        return browser.get(url + "-preview", headers=staff, params=params)

    def post(plan, **params):
        return browser.post(url, headers=staff, json={
            "reason": "언어별 재채점", "expected_revision": plan["revision"],
            "expected_selection": plan["selection"], **params,
        })

    def add(language, *, pending=False, legacy=False):
        identifier = create(browser)["id"]
        if not pending:
            finish(identifier)
        with connect() as db:
            db.execute("UPDATE submissions SET language=? WHERE id=?", (language, identifier))
            if legacy:
                db.execute("UPDATE submissions SET language_catalog='legacy-v1' WHERE id=?", (identifier,))
        return identifier

    first = add("python311")
    initial = preview(**scope).json()
    assert post(initial).status_code == 409  # Identical IDs, different scope.
    second = add("python311")
    assert post(initial, **scope).status_code == 409
    pypy = add("pypy3")
    add("python311", legacy=True)
    add("python311", pending=True)
    add("cpp17", pending=True)
    add("cpp20", legacy=True)
    plan = preview(**scope).json()
    for invalid in ({"language": "unknown"}, {"language_family": ""}, {"language": "cpp17", "language_family": "cpp"}):
        assert preview(**invalid).status_code == post(plan, **invalid).status_code == 422
    assert (plan["busy"], plan["legacy"]) == (1, 1)
    assert set(plan["available_languages"]) == {"python311", "pypy3", "cpp17", "cpp20"}
    assert all(plan[key] == value for key, value in scope.items())
    assert post(plan, language="cpp17").status_code == 409
    add("cpp17")  # A new submission outside the scope leaves the plan valid.
    response = post(plan, **scope)
    assert response.status_code == 202
    ids = {first, second} | ({pypy} if "pypy3" in expected else set())
    assert response.json()["total"] == plan["eligible"] == len(ids)
    assert response.json()["skipped_legacy"] == 1
    with connect() as db:
        assert {row[0] for row in db.execute("SELECT submission_id FROM rejudge_items")} == ids


def test_problem_rejudge_snapshots_all_pages_and_versions_without_rerunning_busy_jobs(sharing, monkeypatch):
    from problems_service import core_judge, rejudging
    from test_rejudging import final
    from test_revisions import change_statement

    browser, users = sharing
    users['staff'] = users['manager'].model_copy(update={
        'account_id': 'staff', 'permissions': ['problems.rejudge']})
    users['other'] = users['other'].model_copy(update={'permissions': ['problems.rejudge']})
    staff = headers('staff')
    base = '/api/problems/1'
    feed = base + '/submissions?scope=all&limit=1&handle=reader'
    url = base + '/rejudge'
    first = create(browser)['id']
    finish(first)
    change_statement(title='Corrected')
    second = create(browser, 'reader')['id']
    finish(second, 'wrong_answer', 0)
    legacy = create(browser)['id']
    finish(legacy)
    hidden = create(browser)['id']
    finish(hidden)
    busy = create(browser)['id']
    another_problem()
    unrelated = create(browser, problem_id=2)['id']
    finish(unrelated)
    with connect() as db:
        db.execute("UPDATE submissions SET language_catalog='legacy-v1' WHERE id=?", (legacy,))
        db.execute("UPDATE submissions SET author_handle='admin' WHERE id=?", (hidden,))

    def preview():
        response = browser.get(url + '-preview', headers=staff)
        assert response.status_code == 200, response.text
        return response.json()

    assert browser.get(url + '-preview').status_code == 401
    plan = preview()
    assert (plan['revision'], plan['eligible'], plan['busy'], plan['legacy']) == (2, 2, 1, 1)
    body = dict(expected_revision=2, expected_selection=plan['selection'], reason='전체 재채점 확인')
    for user in ('manager', 'other', 'author'):
        assert browser.get(url + '-preview', headers=headers(user)).status_code == 403
        assert browser.post(url, headers=headers(user), json=body).status_code == 403
        assert 'bulk_rejudge' not in browser.get(feed, headers=headers(user)).json()
    assert browser.post(url, headers=staff, json=dict(body, reason=' ')).status_code == 422
    assert browser.post(url, headers=staff, json=dict(body, expected_revision=1)).status_code == 409
    finish(second)
    assert browser.post(url, headers=staff, json=body).status_code == 409
    body.update(expected_selection=preview()['selection'])
    response = browser.post(url, headers=staff, json=body)
    assert response.status_code == 202, response.text
    assert response.json()['total'] == 2 and response.json()['skipped_legacy'] == 1
    assert browser.post(url, headers=staff, json=body).status_code == 409
    page = browser.get(feed, headers=staff).json()
    assert page['total'] == 1 and page['bulk_rejudge']['latest']['total'] == 2
    assert page['items'][0]['rejudge']['pending']
    with connect() as db:
        assert {r[0] for r in db.execute("SELECT submission_id FROM rejudge_items")} == {first, second}
        assert db.execute('SELECT count(*) FROM rejudge_requests').fetchone()[0] == 1
    # Let the existing waiting submission finish independently.
    finish(busy)
    monkeypatch.setattr(core_judge, 'submit_snapshot', lambda op, snapshot, **kwargs: final(op))
    for _ in range(2):
        assert rejudging.process_one()
        assert submissions.process_one()
        assert rejudging.process_one()
    with connect() as db:
        assert {r[0] for r in db.execute('SELECT submission_id FROM submission_attempts')} == {first, second}
    latest = browser.get(feed, headers=staff).json()['bulk_rejudge']['latest']
    assert latest['status'] == 'completed' and latest['completed'] == 2
    assert latest['failed'] == latest['skipped'] == 0
    assert browser.post(url, headers=staff, json=body).status_code == 409
