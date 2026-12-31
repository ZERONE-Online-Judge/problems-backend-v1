"""People-based sorting, safe submission filters and conditional source access."""

import json
import sqlite3

import pytest

from problems_service import judge_status, revisions
from problems_service.db import connect, init_db, now
from test_problems_community import ALICE, POSTS, community
from test_public_submissions import queue
from test_revisions import problem
from test_submission_sharing import another_problem, create, finish, headers, sharing


def insert(db, identifier, problem=1, account="author", language="python311", status="accepted", source="# 한글😀\nprint(1)"):
    revision = revisions.ensure_current_revision(db, problem)
    stamp = now()
    db.execute("""INSERT INTO submissions(id,problem_id,account_id,author_handle,language,source_code,
                    status,created_at,updated_at,problem_revision_id)
                  VALUES(?,?,?,?,?,?,?,?,?,?)""",
               (identifier,problem,account,account,language,source,status,stamp,stamp,revision["id"]))


def test_sort_counts_people_and_places_unattempted_ratios_last_before_pagination(sharing):
    browser,_ = sharing
    for identifier in (2,3,4):
        another_problem(identifier)
    with connect() as db:
        for index,(pid,account,status) in enumerate([
            (1,"alice","accepted"),(1,"alice","accepted"),(1,"alice","accepted"),(1,"bob","wrong_answer"),
            (2,"alice","accepted"),(2,"bob","wrong_answer"),(2,"carol","wrong_answer"),
            (3,"alice","accepted"),(4,"ignored","compile_error"),(4,"ignored","system_error"),
            (4,"ignored","waiting"),
        ]):
            insert(db,str(index),problem=pid,account=account,status=status)
    expected = {
        "attempted_asc":["4","3","1","2"],"attempted_desc":["2","1","3","4"],
        "solve_rate_asc":["2","1","3","4"],"solve_rate_desc":["3","1","2","4"],
    }
    for sort, order in expected.items():
        response = browser.get('/api/problems',params={'sort':sort})
        assert response.status_code == 200,response.text
        data = response.json()
        assert [row['id']for row in data['items']] == order
        counts = {row['id']:(row['attempted_count'],row['solved_count'])for row in data['items']}
        assert counts == {'1':(2,1),'2':(3,1),'3':(1,1),'4':(0,0)}
        page = browser.get('/api/problems',params={'sort':sort,'limit':1,'offset':1}).json()
        assert page['total']==4 and [row['id']for row in page['items']]==order[1:2]
    assert browser.get('/api/problems?sort=solve_rate_invalid').status_code==422


@pytest.mark.parametrize('path',[
    '/api/public/submissions','/api/problems/1/submissions','/api/submissions',
])
def test_submission_filters_share_family_exact_version_handle_and_verdict_rules(sharing,path):
    browser,_ = sharing
    seeds = [
        ('c','c99','accepted'),('cpp17','cpp17','wrong_answer'),('cpp20','cpp20','time_limit_exceeded'),
        ('py','python311','accepted'),('pypy','pypy3','runtime_error'),('legacy','python3','memory_limit_exceeded'),
        ('java','java17','output_limit_exceeded'),('java25','java25','compile_error'),
        ('system','cpp23','system_error'),('busy','python313','judging'),
    ]
    source = '# 한글😀\nprint(1)'
    with connect() as db:
        for identifier,language,status in seeds:
            insert(db,identifier,language=language,status=status,source=source)
        insert(db,'other-person',account='reader',language='cpp17')
    auth = headers('author')
    fetch = lambda **params: browser.get(path,headers=auth,params=params)
    family = fetch(language_family='python')
    assert family.status_code==200,family.text
    assert {item['id']for item in family.json()['items']}=={'py','pypy','legacy','busy'}
    for item in family.json()['items']:
        assert item['source_length_bytes']==len(source.encode('utf-8'))
        assert {'source_code','account_id','pinned_judge_spec','core_operation_id','testcase_results'}.isdisjoint(item)
    exact = fetch(language_family='cpp',language='cpp17',handle='AUTHOR',status='wrong_answer').json()
    assert exact['total']==1 and exact['items'][0]['id']=='cpp17'
    assert fetch(language_family='python',language='cpp17').json()['total']==0
    assert fetch(language='python3').json()['total']==1
    full = fetch(language_family='python').json()
    page = fetch(language_family='python',limit=1,offset=1).json()
    assert page['total']==4 and page['items']==full['items'][1:2]
    assert any(item['status']=='system_error'for item in fetch().json()['items'])
    for params in ({'status':'system_error'},{'status':'invented'},{'language_family':'invented'},
                   {'language_family':"cpp' OR 1=1"},{'language':'invented'}):
        assert fetch(**params).status_code==422
    if path=='/api/submissions':
        assert all(item['is_own']for item in fetch().json()['items'])
        assert fetch(handle='reader').json()['total']==0
    own = browser.get('/api/submissions/py',headers=auth)
    assert own.status_code==200 and own.json()['source_length_bytes']==len(source.encode('utf-8'))


def test_scoped_estimates_use_one_queue_snapshot_and_include_local_fifo(sharing,monkeypatch):
    browser,_ = sharing
    first = create(browser)
    second = create(browser)
    dispatched = create(browser)
    with connect() as db:
        db.execute('UPDATE submissions SET run_id=id WHERE id=?',(dispatched['id'],))
    calls=[]
    telemetry=queue(waiting_count=1,active_count=2,free_slots=0,waiting_positions={dispatched['id']:0})
    monkeypatch.setattr(judge_status,'snapshot',lambda:(calls.append(1)or telemetry))
    for path in ('/api/problems/1/submissions','/api/submissions'):
        before=len(calls)
        response=browser.get(path,headers=headers('author'))
        assert response.status_code==200,response.text
        assert len(calls)==before+1
        items={row['id']:row for row in response.json()['items']}
        assert items[first['id']]['estimated_start_seconds']==8
        assert items[second['id']]['estimated_start_seconds']==16
        assert items[dispatched['id']]['estimated_start_seconds']==8
        assert all(row['estimate_reason']=='estimated'for row in items.values())
    detail=browser.get('/api/submissions/'+first['id'],headers=headers('author')).json()
    assert detail['estimated_start_seconds']==8
    monkeypatch.setattr(judge_status,'snapshot',lambda:None)
    offline=browser.get('/api/problems/1/submissions',headers=headers('author')).json()['items']
    assert all(row['estimated_start_seconds']is None and row['estimate_reason']=='offline'for row in offline)
    monkeypatch.setattr(judge_status,'snapshot',lambda:telemetry.model_copy(update={'paused':True}))
    paused=browser.get('/api/problems/1/submissions',headers=headers('author')).json()['items']
    assert all(row['estimated_start_seconds']is None and row['estimate_reason']=='paused'for row in paused)
    with connect() as db:
        db.execute("UPDATE submissions SET status='judging' WHERE id=?",(first['id'],))
    started=browser.get('/api/submissions/'+first['id'],headers=headers('author')).json()
    assert started['estimated_start_seconds']is None and started['estimate_reason']=='started'


def test_accepted_only_sharing_checks_this_result_and_requester_permission(sharing):
    browser,_=sharing
    reader=create(browser,'reader');finish(reader['id'])
    response=browser.post('/api/problems/1/submissions',headers=headers('author'),json={
        'language':'python311','source_code':'print("conditional-source")','code_public':False,
        'code_public_only_when_accepted':True})
    assert response.status_code==202,response.text
    item=response.json();identifier=item['id']
    assert item['code_public']is True and item['code_public_only_when_accepted']is True
    with connect()as db:
        # A previous API that only reads code_public must deny this source,
        # even if an automatic deployment rollback follows a new submission.
        row=db.execute('SELECT code_public,code_public_only_when_accepted FROM submission_sharing WHERE submission_id=?',
                       (identifier,)).fetchone()
        assert tuple(row)==(0,1)
    for status,score in [('waiting',100),('preparing',100),('judging',100),('compile_error',100),
                         ('system_error',100),('wrong_answer',50),('runtime_error',50)]:
        finish(identifier,status,score)
        assert browser.get('/api/submissions/'+identifier,headers=headers('reader')).status_code==403
        feed=browser.get('/api/problems/1/submissions',headers=headers('reader')).json()['items']
        target=next(row for row in feed if row['id']==identifier)
        assert target['source_access_reason']=='accepted_required' and target['can_view_source']is False
        assert browser.get('/api/submissions/'+identifier,headers=headers('author')).status_code==200
        assert browser.get('/api/submissions/'+identifier,headers=headers('manager')).status_code==200
    finish(identifier,'accepted',100)
    assert browser.get('/api/submissions/'+identifier,headers=headers('reader')).status_code==200
    assert browser.get('/api/submissions/'+identifier,headers=headers('other')).status_code==403
    finish(identifier,'wrong_answer',100)
    # A pinned full-score IOI result counts as solved, never a partial result.
    assert browser.get('/api/submissions/'+identifier,headers=headers('reader')).status_code==200
    with connect()as db:
        before=revisions.ensure_current_revision(db,1)
        spec=json.loads(before['judge_spec']);spec['subtasks'][0]['points']=200
        revisions._publish(db,dict(db.execute('SELECT * FROM publications WHERE id=1').fetchone()),before,
            title=before['title'],document=json.loads(before['document']),judge_spec=spec,digest=before['digest'],
            asset_digest=before['asset_digest'],actor='manager',reason='Fixture scoring revision',source={})
    assert browser.get('/api/submissions/'+identifier,headers=headers('reader')).status_code==200
    with connect()as db:
        db.execute('UPDATE submissions SET problem_revision_id=NULL WHERE id=?',(identifier,))
    assert browser.get('/api/submissions/'+identifier,headers=headers('reader')).status_code==403
    # The old opt-in remains public even for a wrong attempt if this extra
    # condition is absent. Both controls are explicit and backward compatible.
    unrestricted=create(browser,public=True)
    assert unrestricted['code_public_only_when_accepted']is False
    assert browser.get('/api/submissions/'+unrestricted['id'],headers=headers('reader')).status_code==200
    private=browser.post('/api/problems/1/submissions',headers=headers('author'),json={
        'language':'python311','source_code':'print(1)','code_public':False,'code_public_only_when_accepted':False}).json()
    assert private['code_public']is False and private['code_public_only_when_accepted']is False
    finish(private['id'])
    assert browser.get('/api/submissions/'+private['id'],headers=headers('reader')).status_code==403
    for value in ('true',1,None,[]):
        bad=browser.post('/api/problems/1/submissions',headers=headers('author'),json={
            'language':'python311','source_code':'print(1)','code_public_only_when_accepted':value})
        assert bad.status_code==422


def test_credits_only_show_visible_questions_once_per_problem_and_role(sharing):
    browser, users = sharing
    users["staff"] = users["manager"].model_copy(update={"permissions": ["problems.community.manage"]})
    staff = headers("staff")
    author = headers("author")
    another_problem()
    accepted = browser.put("/api/community/guide", headers=author, json={"version": 1, "accepted": True})
    assert accepted.status_code == 200

    def credits(problem_id=1):
        return browser.get(f"/api/problems/{problem_id}").json()["contributors"]

    def question():
        post = browser.post(POSTS, headers=author, json={"category": "question", "title": "오류",
                            "body": "내용", "question_type": "judge_error", "problem_id": "1"})
        assert post.status_code == 201, post.text
        return POSTS + "/" + post.json()["post_id"]

    first, second = question(), question()
    endpoint = first + "/question-status"
    payload = {"question_status": "in_progress", "question_credit": "data"}
    assert browser.put(endpoint, headers=author, json=payload).status_code == 403
    assert browser.put(endpoint, headers=staff, json={**payload, "question_credit": "other"}).status_code == 422
    assert credits() == []
    assert browser.put(endpoint, headers=staff, json=payload).status_code == 200
    assert browser.put(endpoint, headers=staff, json={"question_status": "resolved"}).status_code == 200
    assert browser.get(first, headers=staff).json()["post"]["question_credit"] == "data"
    assert browser.put(second + "/question-status", headers=staff, json=payload).status_code == 200
    credit = [{"kind": "data", "handle": "author"}]
    assert credits() == credit and credits(2) == []
    assert browser.delete(second, headers=author).is_success
    assert credits() == credit
    assert browser.put(first + "/visibility", headers=staff, json={"hidden": True, "reason": "spam"}).is_success
    assert credits() == []
    assert browser.put(first + "/visibility", headers=staff, json={"hidden": False}).is_success
    assert credits() == credit
    assert browser.put(endpoint, headers=staff, json={**payload, "question_credit": None}).is_success
    assert credits() == []


def test_question_types_keep_existing_categories_and_problem_links(community):
    with connect()as db:
        db.execute("""INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,
                        title,document,judge_spec,status,requested_at)
                      VALUES(1,'editor','one',1,'digest','author','author','문제','{}','{}','approved',?)""",(now(),))
    for subtype in ('question','statement_error','judge_error','translation_error','other'):
        response=community.post(POSTS,headers=ALICE,json={'category':'question','question_type':subtype,
            'title':subtype,'body':'내용','problem_id':'1'})
        assert response.status_code==201,response.text
        created=response.json()
        assert created['category']=='question'and created['question_type']==subtype and created['problem_id']=='1'
        selected=community.get(POSTS,params={'question_type':subtype,'problem_id':'1'}).json()
        assert selected['total']==1 and selected['items'][0]['post_id']==created['post_id']
    default=community.post(POSTS,headers=ALICE,json={'category':'question','title':'기본','body':'내용'})
    assert default.json()['question_type']=='question'
    general=community.post(POSTS,headers=ALICE,json={'category':'general','title':'일반','body':'내용'})
    assert general.json()['question_type']is None
    assert community.post(POSTS,headers=ALICE,json={'category':'general','question_type':'judge_error',
        'title':'잘못된 조합','body':'내용'}).status_code==422
    assert community.get(POSTS,params={'question_type':'invented'}).status_code==422
    assert community.get(POSTS,params={'question_type':'question','category':'general'}).status_code==422


def test_unrelated_scoring_revision_cannot_publish_code_or_unlock_a_reader(sharing):
    browser,_=sharing
    another_problem()
    reader=create(browser,'reader');finish(reader['id'])
    target=browser.post('/api/problems/1/submissions',headers=headers('author'),json={
        'language':'python311','source_code':'print(1)','code_public':True,
        'code_public_only_when_accepted':True}).json()
    finish(target['id'],'wrong_answer',50)
    with connect()as db:
        foreign=revisions.ensure_current_revision(db,2)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE submissions SET problem_revision_id=? WHERE id=?',(foreign['id'],target['id']))
    assert browser.get('/api/submissions/'+target['id'],headers=headers('reader')).status_code==403
    finish(reader['id'],'wrong_answer',50)
    with connect()as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE submissions SET problem_revision_id=? WHERE id=?',(foreign['id'],reader['id']))
    problem=browser.get('/api/problems/1',headers=headers('reader')).json()
    assert problem['has_solved']is False


def test_unencodable_source_is_validation_error_not_server_error(sharing):
    browser,_=sharing
    response=browser.post('/api/problems/1/submissions',headers={**headers('author'),'Content-Type':'application/json'},
                          content=json.dumps({'language':'python311','source_code':'\ud800'}))
    assert response.status_code==422


def test_additive_policy_migration_does_not_rewrite_existing_records(sharing):
    browser,_=sharing
    original=create(browser,public=True)
    with connect()as db:
        db.execute('ALTER TABLE submission_sharing DROP COLUMN code_public_only_when_accepted')
        db.execute('ALTER TABLE community_posts DROP COLUMN question_credit')
        db.execute('ALTER TABLE community_posts DROP COLUMN question_status')
        db.execute('ALTER TABLE community_posts DROP COLUMN question_type')
        db.execute('ALTER TABLE community_posts DROP COLUMN edited_at')
        db.execute("""INSERT INTO community_posts(post_id,author_account_id,author_handle,title,body,category,created_at)
                    VALUES('legacy','author','author','질문','본문','question',?)""",(now(),))
        before={table:[tuple(row)for row in db.execute('SELECT * FROM '+table)]for table in
                ('submissions','submission_attempts','submission_sharing','community_posts')}
    init_db();init_db()
    with connect()as db:
        for table in ('submissions','submission_attempts'):
            assert [tuple(row)for row in db.execute('SELECT * FROM '+table)]==before[table]
        columns='submission_id,problem_id,submission_number,code_public'
        assert [tuple(row)for row in db.execute('SELECT '+columns+' FROM submission_sharing')]==before['submission_sharing']
        assert db.execute('SELECT code_public_only_when_accepted FROM submission_sharing').fetchone()[0]==0
        assert db.execute("SELECT question_type FROM community_posts WHERE post_id='legacy'").fetchone()[0]is None
        assert db.execute("SELECT edited_at FROM community_posts WHERE post_id='legacy'").fetchone()[0] is None
        assert [tuple(row)for row in db.execute('SELECT post_id,author_account_id,author_handle,title,body,category,problem_id,created_at FROM community_posts')]==before['community_posts']
    assert browser.get('/api/submissions/'+original['id'],headers=headers('author')).json()['code_public']is True
    legacy = browser.get('/api/community/posts/legacy').json()['post']
    assert legacy['question_type'] == 'question' and legacy['question_status'] is None


def test_admin_submissions_are_excluded_before_public_pagination(sharing):
    client, users = sharing
    users["admin"] = users["author"].model_copy(update={"handle": "admin", "account_id": "admin"})
    with connect() as db:
        insert(db, "first", account="reader")
        insert(db, "last", account="admin")
        db.execute("UPDATE submissions SET score=100 WHERE id IN ('first','last')")
    for path in ("/api/public/submissions", "/api/problems/1/submissions", "/api/problems/1/records"):
        page = client.get(path, params={"limit": 1}).json()
        assert page["total"] == 1
        assert page["items"][0]["author_handle"] == "reader"
    for path in ("/api/public/submissions", "/api/problems/1/submissions"):
        assert client.get(path + "?handle=admin").json()["total"] == 0
    assert client.get("/api/submissions/last", headers={"Authorization": "Bearer reader"}).status_code == 404
    auth = {"Authorization": "Bearer admin"}
    assert client.get("/api/submissions", headers=auth).json()["total"] == 1
    assert client.get("/api/problems/1/submissions?scope=mine", headers=auth).json()["total"] == 1
