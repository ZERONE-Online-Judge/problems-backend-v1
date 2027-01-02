import copy
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4
import zipfile

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from problems_service import core_admin, core_judge, publication_updates as updates, publications, revisions, source_registry, sso
from problems_service.config import settings
from problems_service.db import connect, init_db, now
from problems_service.main import app

PROJECT = 'a' * 32
OWNER = {'account_id': 'owner', 'handle': 'creator'}
ALL = frozenset({'problems.review.view', 'problems.review.decide', 'problems.content.update', 'problems.judge.update'})


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'data_dir', tmp_path / 'data')
    monkeypatch.setattr(sso, 'enabled', lambda: True)
    access = {'permissions': []}
    def account(action, body):
        if action == "public-profiles":
            return {"profiles": {}}
        if action == "public-profiles/by-handle":
            return {"handle": body["handle"], "account_id": "id-" + body["handle"]}
        return {'account_id': body['account_id'], **access}
    monkeypatch.setattr(sso, 'call', account)
    init_db()
    def package(label, statement=None, output=b'3\n'):
        document = dict(title=label, statement=statement or label, default_language='ko', translations={},
                        languages=['cpp17'], time_limit_ms=1000, memory_limit_mb=128, assets={})
        spec = dict(testcases=[dict(index=1, input='1.in', output='1.out',
                                   input_sha=hashlib.sha256(b'1 2\n').hexdigest(), answer_sha=hashlib.sha256(output).hexdigest())],
                    resources=[], subtasks=[], language_resource_limits={})
        path = tmp_path / (uuid4().hex + '.zip')
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('manifest.json', json.dumps({'files': []}))
            archive.writestr('1.in', b'1 2\n')
            archive.writestr('1.out', output)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        validated = {'document': document, 'judge': spec}
        return path, digest, validated
    original_path, original_digest, original = package('Original')
    publications.archive_path(original_digest).write_bytes(original_path.read_bytes())
    with connect() as db:
        db.execute('''INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,
                      title,document,judge_spec,status,requested_at) VALUES(1,'editor',?,1,?,'owner','creator',
                      'Original',?,?,'approved',?)''',
                   (PROJECT, original_digest, json.dumps(original['document']), json.dumps(original['judge']), now()))
        revisions.ensure_current_revision(db, 1)
    def prepare(label='Corrected', *, author=OWNER, project=PROJECT, expected=1, output=b'3\n'):
        path, digest, candidate = package(label, output=output)
        monkeypatch.setattr(core_judge, 'validate_package', lambda stream: copy.deepcopy(candidate))
        return updates.prepare_update(path, digest, project, 2, author, 1, expected)
    return package, prepare, access


def test_pending_update_keeps_public_id_statement_workbooks_and_pinned_submissions(fixture):
    _, prepare, _ = fixture
    with connect() as db:
        old = dict(db.execute('SELECT * FROM publications WHERE id=1').fetchone())
        db.execute('''INSERT INTO submissions(id,problem_id,account_id,language,source_code,created_at,updated_at,problem_revision_id)
                      VALUES('existing',1,'member','cpp17','int main(){}',?,?,?)''', (now(), now(), old['current_revision_id']))
    proposed = prepare()
    assert proposed['status'] == 'pending' and proposed['target_problem_id'] == '1'
    with connect() as db:
        assert dict(db.execute('SELECT * FROM publications WHERE id=1').fetchone()) == old
        assert db.execute('SELECT count(*) FROM publications').fetchone()[0] == 1
        result = updates.decide(db, proposed['id'], updates.Decision(decision='approve', expected_revision=1),
                                SimpleNamespace(account_id='manager', permissions=ALL))
        assert result['problem_id'] == '1'
    with connect() as db:
        current = db.execute('SELECT * FROM publications WHERE id=1').fetchone()
        assert current['title'] == 'Corrected' and current['revision_number'] == 2
        assert db.execute("SELECT problem_revision_id FROM submissions WHERE id='existing'").fetchone()[0] == old['current_revision_id']
        assert db.execute('SELECT title FROM problem_revisions WHERE id=?', (old['current_revision_id'],)).fetchone()[0] == 'Original'


def test_foreign_author_cannot_update_but_signed_project_collaborator_can(fixture):
    _, prepare, access = fixture
    outsider = {'account_id': 'other', 'handle': 'other'}
    with pytest.raises(HTTPException) as error:
        prepare(author=outsider, project='b' * 32)
    assert error.value.status_code == 403
    proposed = prepare(author=outsider)
    assert proposed['author_id'] == 'other'
    with connect() as db:
        targets = updates.target_rows(db, outsider, access, PROJECT)
        assert [row['id'] for row in targets] == ['1']
        assert updates.target_rows(db, outsider, access, 'b' * 32) == []


def test_pinned_target_resolves_only_its_own_known_algorithms(fixture, monkeypatch):
    from problems_service import solved_metadata
    _, _, access = fixture
    other_project = 'b' * 32
    with connect() as db:
        def pinned():
            return updates.target_rows(db, OWNER, access, other_project, 1)[0]
        assert pinned()["algorithm_ids"] == []
        assert updates.target_rows(db, OWNER, access, other_project) == []
        assert updates.target_rows(db, OWNER, {"permissions": ALL}, other_project) == []
        assert "algorithm_ids" not in updates.target_rows(db, OWNER, access, PROJECT)[0]
        with pytest.raises(HTTPException) as denied:
            updates.target_rows(db, {"account_id": "other"}, access, other_project, 1)
        assert denied.value.status_code == 403
        monkeypatch.setattr(solved_metadata, "rows", lambda numbers: [solved_metadata.ProblemMetadata(1, 5, 1, ["bfs", "unknown"])])
        assert pinned()["algorithm_ids"] == []
        db.execute("UPDATE publications SET document=json_set(document, '$.algorithm_ids', json_array('implementation')) WHERE id=1")
        assert pinned()["algorithm_ids"] == ["implementation"]
        db.execute("UPDATE publications SET document=json_set(document, '$.algorithm_ids', json_array('dp', 'private')) WHERE id=1")
        assert pinned()["algorithm_ids"] == ["dp"]
        assert "document" not in pinned()


@pytest.mark.parametrize("verified_tags", [[], ["implementation"], ["dp"]])
def test_backfilled_tags_only_count_as_an_edit_when_changed(fixture, monkeypatch, verified_tags):
    _, prepare, _ = fixture
    with connect() as db:
        db.execute("UPDATE publications SET document=json_set(document, '$.algorithm_ids', json_array('implementation')) WHERE id=1")
    if verified_tags:
        monkeypatch.setattr(updates.catalog_algorithms, "attach_editor_tags",
                            lambda path, doc: doc.update(algorithm_ids=verified_tags))
    request = prepare(project='b' * 32)
    with connect() as db:
        row = db.execute("SELECT * FROM problem_update_requests WHERE id=?", (request["id"],)).fetchone()
        proposal = updates.detail(db, row)
        assert ("알고리즘 분류" in proposal["diff"]["sections"]) == (verified_tags == ["dp"])
        expected = verified_tags or ["implementation"]
        assert json.loads(row["document"])["algorithm_ids"] == expected
        updates.decide(db, request["id"], updates.Decision(decision="approve", expected_revision=1),
                       SimpleNamespace(account_id="operator", permissions=ALL))
        assert json.loads(db.execute("SELECT document FROM publications WHERE id=1").fetchone()[0])["algorithm_ids"] == expected


def test_granted_manager_can_propose_imported_problem_and_revoke_during_validation(fixture, monkeypatch):
    package, _, access = fixture
    operator = {'account_id': 'operator', 'handle': 'operator'}
    access['permissions'] = ['problems.judge.update']
    path, digest, candidate = package('New')
    def revoke(stream):
        access['permissions'] = []
        return candidate
    monkeypatch.setattr(core_judge, 'validate_package', revoke)
    with pytest.raises(HTTPException) as error:
        updates.prepare_update(path, digest, 'b' * 32, 1, operator, 1, 1)
    assert error.value.status_code == 403
    with connect() as db:
        assert db.execute('SELECT count(*) FROM problem_update_requests').fetchone()[0] == 0


def test_approve_requires_affected_scope_and_current_base(fixture):
    _, prepare, _ = fixture
    proposed = prepare(output=b'4\n')
    with connect() as db, pytest.raises(HTTPException) as error:
        updates.decide(db, proposed['id'], updates.Decision(decision='approve', expected_revision=1),
                       SimpleNamespace(account_id='reviewer', permissions=frozenset({'problems.review.decide', 'problems.content.update'})))
    assert error.value.status_code == 403
    with connect() as db:
        revisions.update_statement(db, 1, expected_revision=1, changes={'title': 'Concurrent'}, actor='m', reason='수정')
    with connect() as db, pytest.raises(HTTPException) as error:
        updates.decide(db, proposed['id'], updates.Decision(decision='approve', expected_revision=2),
                       SimpleNamespace(account_id='reviewer', permissions=ALL))
    assert error.value.status_code == 409
    with connect() as db:
        assert db.execute('SELECT status FROM problem_update_requests').fetchone()[0] == 'pending'


def test_feedback_requires_note_is_author_visible_and_terminal_is_final(fixture):
    _, prepare, _ = fixture
    proposed = prepare()
    actor = SimpleNamespace(account_id='reviewer', permissions=frozenset({'problems.review.decide'}))
    with connect() as db, pytest.raises(HTTPException) as error:
        updates.decide(db, proposed['id'], updates.Decision(decision='request_changes', expected_revision=1), actor)
    assert error.value.status_code == 422
    with connect() as db:
        feedback = updates.decide(db, proposed['id'], updates.Decision(decision='request_changes', expected_revision=1, note='예제를 확인해 주세요'), actor)
        assert feedback['status'] == 'changes_requested' and feedback['review_note'] == '예제를 확인해 주세요'
    with connect() as db:
        updates.decide(db, proposed['id'], updates.Decision(decision='reject', expected_revision=1, note='반려'), actor)
    with connect() as db, pytest.raises(HTTPException) as error:
        updates.decide(db, proposed['id'], updates.Decision(decision='approve', expected_revision=1), actor)
    assert error.value.status_code == 409


def test_old_editor_route_cannot_infer_the_latest_revision(fixture, monkeypatch):
    package, _, _ = fixture
    path, digest, _ = package('Updated')
    monkeypatch.setattr(core_judge, 'validate_package', lambda stream: pytest.fail("unexpected validation"))
    with connect() as db:
        original_digest = db.execute("SELECT digest FROM publications WHERE id=1").fetchone()[0]
    retry = publications.prepare_request(publications.archive_path(original_digest), original_digest, PROJECT, 1, OWNER)
    assert retry["problem_id"] == "1" and retry["status"] == "approved"
    with pytest.raises(HTTPException) as denied:
        publications.prepare_request(path, digest, PROJECT, 2, OWNER)
    assert denied.value.status_code == 409 and "최신 승인본" in denied.value.detail
    with connect() as db:
        assert db.execute('SELECT count(*) FROM publications').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM problem_update_requests').fetchone()[0] == 0


def test_initial_pending_cannot_be_approved_as_second_public_problem(fixture):
    with connect() as db:
        db.execute('''INSERT INTO publications(source_kind,source_id,source_revision,digest,author_id,author_name,
                      title,document,judge_spec,status,requested_at) SELECT source_kind,source_id,2,'second',author_id,author_name,
                      title,document,judge_spec,'pending',requested_at FROM publications WHERE id=1''')
    with connect() as db, pytest.raises(HTTPException) as error:
        publications.review_decision(2, publications.Decision(decision='approve'), db, SimpleNamespace(account_id='reviewer'))
    assert error.value.status_code == 409
    with connect() as db:
        assert db.execute("SELECT count(*) FROM publications WHERE status='approved'").fetchone()[0] == 1


def test_decider_lookup_never_leaks_raw_document_or_testcase_data(fixture, monkeypatch):
    _, prepare, _ = fixture
    proposed = prepare(output=b'private answer')
    actor = SimpleNamespace(account_id='reviewer', permissions=frozenset({'problems.review.decide'}))
    monkeypatch.setitem(app.dependency_overrides, core_admin.require_core_admin, lambda: None)
    monkeypatch.setitem(app.dependency_overrides, updates.review_decider, lambda: actor)
    response = TestClient(app).get('/api/internal/core-admin/problem-updates/lookup')
    assert response.status_code == 200
    item = response.json()['data']['items'][0]
    assert item['id'] == proposed['id'] and item['current_revision'] == 1
    assert set(item['required_permissions']) == {'problems.content.update', 'problems.judge.update'}
    assert not {'document', 'problem', 'judge_spec', 'diff', 'author_id', 'digest'} & item.keys()
    assert 'private answer' not in response.text


def test_signed_update_upload_is_bounded_and_cannot_accept_unsigned_body(fixture, monkeypatch):
    _, _, _ = fixture
    monkeypatch.setitem(app.dependency_overrides, publications.signed_editor, lambda: ('creator@example.test', hashlib.sha256(b'expected').hexdigest()))
    monkeypatch.setattr(publications, 'publishing_account', lambda email: OWNER)
    client = TestClient(app)
    url = '/api/editor/problems/publication-updates'
    params = dict(source_problem_id=PROJECT, source_revision=2, target_problem_id=1, expected_revision=1)
    assert client.post(url, params=params, content=b'expected', headers={'Content-Type': 'application/zip'}).status_code == 409
    assert client.post(url, params={**params, 'base_kind': 'contest'}, content=b'expected').status_code == 422
    params['base_kind'] = 'published'
    response = client.post(url, params=params, content=b'wrong', headers={'Content-Type': 'application/zip'})
    assert response.status_code == 401 and response.json()['error']['message']
    assert response.headers['cache-control'] == 'private, no-store'
    monkeypatch.setattr(publications, 'MAX_PACKAGE', 4)
    response = client.post(url, params=params, content=b'large', headers={'Content-Type': 'application/zip'})
    assert response.status_code == 413
    with connect() as db:
        assert db.execute('SELECT count(*) FROM problem_update_requests').fetchone()[0] == 0


def test_identical_editor_package_can_be_rebased_after_a_concurrent_public_edit(fixture, monkeypatch):
    package, _, _ = fixture
    path, digest, candidate = package('Corrected')
    monkeypatch.setattr(core_judge, 'validate_package', lambda stream: copy.deepcopy(candidate))
    first = updates.prepare_update(path, digest, PROJECT, 2, OWNER, 1, 1)
    assert updates.prepare_update(path, digest, PROJECT, 2, OWNER, 1, 1)['id'] == first['id']
    with connect() as db:
        revisions.update_statement(db, 1, expected_revision=1, changes={'title': 'Concurrent'}, actor='manager', reason='정정')
    second = updates.prepare_update(path, digest, PROJECT, 2, OWNER, 1, 2)
    assert second['id'] != first['id'] and second['base_revision'] == 2
    with connect() as db:
        approved = updates.decide(db, second['id'], updates.Decision(decision='approve', expected_revision=2),
                                  SimpleNamespace(account_id='reviewer', permissions=ALL))
        assert approved['problem_id'] == '1'
    with connect() as db:
        assert db.execute('SELECT revision_number FROM publications WHERE id=1').fetchone()[0] == 3
        assert db.execute('SELECT count(*) FROM publications').fetchone()[0] == 1


def test_contest_project_link_approved_during_initial_validation_cannot_create_a_second_id(fixture, monkeypatch):
    package, _, _ = fixture
    monkeypatch.setattr(core_judge, 'enabled', lambda: True)
    with connect() as db:
        db.execute("UPDATE publications SET source_kind='contest',source_id='contest/source' WHERE id=1")
        current = dict(db.execute('SELECT * FROM problem_revisions WHERE problem_id=1').fetchone())
    path, digest, candidate = package('Race')

    def link_during_validation(stream):
        with connect() as db:
            db.execute('''INSERT INTO problem_update_requests
                (id,problem_id,base_revision_id,base_revision,source_problem_id,source_revision,digest,
                 author_id,author_name,title,document,judge_spec,status,created_at)
                VALUES(?,1,?,1,?,1,?,'owner','creator','Race',?,?,'approved',?)''',
                (uuid4().hex, current['id'], PROJECT, digest, json.dumps(candidate['document']), json.dumps(candidate['judge']), now()))
        return copy.deepcopy(candidate)
    monkeypatch.setattr(core_judge, 'validate_package', link_during_validation)
    with pytest.raises(HTTPException) as error:
        publications.prepare_request(path, digest, PROJECT, 3, OWNER)
    assert error.value.status_code == 409

    with connect() as db:
        assert db.execute('SELECT count(*) FROM publications').fetchone()[0] == 1
        assert updates.target_rows(db, OWNER, {'permissions': []}, PROJECT)[0]['editor_project_id'] == PROJECT
        db.execute('''INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,
            title,document,judge_spec,status,requested_at) SELECT 2,'editor',?,3,'pending','owner','creator',
            title,document,judge_spec,'pending',requested_at FROM publications WHERE id=1''', (PROJECT,))
    with connect() as db, pytest.raises(HTTPException) as error:
        publications.review_decision(2, publications.Decision(decision='approve'), db, SimpleNamespace(account_id='reviewer'))
    assert error.value.status_code == 409
    with connect() as db:
        assert db.execute("SELECT count(*) FROM publications WHERE status='approved'").fetchone()[0] == 1


def test_oversized_target_id_is_rejected_before_entering_sqlite(fixture, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, publications.signed_editor, lambda: ('creator@example.test', 'a' * 64))
    response = TestClient(app).post('/api/editor/problems/publication-updates', params={
        'source_problem_id': PROJECT, 'source_revision': 2, 'target_problem_id': 2**100, 'expected_revision': 1},
        content=b'', headers={'Content-Type': 'application/zip'})
    assert response.status_code == 422


def test_initial_publication_rechecks_suspension_after_package_validation(fixture, monkeypatch):
    package, _, _ = fixture
    path, digest, candidate = package('New initial')
    with connect() as db:
        db.execute("UPDATE publications SET source_kind='contest',source_id='contest/source' WHERE id=1")
    monkeypatch.setattr(core_judge, 'enabled', lambda: True)
    state = {'suspended': False}
    def identity(action, body):
        if state['suspended']:
            raise HTTPException(401, {'code': 'account_suspended', 'details': {'reason': '정지 사유'}})
        return {'account_id': body['account_id'], 'permissions': []}
    monkeypatch.setattr(sso, 'call', identity)
    def suspend(stream):
        state['suspended'] = True
        return copy.deepcopy(candidate)
    monkeypatch.setattr(core_judge, 'validate_package', suspend)
    with pytest.raises(HTTPException) as error:
        publications.prepare_request(path, digest, PROJECT, 2, OWNER)
    assert error.value.status_code == 401 and error.value.detail['code'] == 'account_suspended'
    with connect() as db:
        assert db.execute('SELECT count(*) FROM publications').fetchone()[0] == 1


@pytest.mark.parametrize("contest,credit", [(None, None), (None, True), ("2026 HEPC", None),
                                            ("2026 HEPC", False), ("2026 HEPC", True)])
def test_original_source_and_author_survive_retries_and_repeated_edits(fixture, monkeypatch, contest, credit):
    package, _, _ = fixture
    manager = SimpleNamespace(account_id="operator", permissions=ALL)
    client = TestClient(app)
    project = "b" * 32
    monkeypatch.setattr(core_judge, "enabled", lambda: True)
    path, digest, validated = package("First")
    validated["document"]["attribution"] = {"credits": [{"kind": "author", "name": "@impostor"}]}
    monkeypatch.setattr(core_judge, "validate_package", lambda stream: copy.deepcopy(validated))
    sections = [{"stage": "본선", "division": "COSS", "code": "A"}, {"division": "Open", "code": "D"}]
    original = publications.prepare_request(path, digest, project, 1, OWNER, contest, credit_author=credit,
                                            source_path=json.dumps({"entries": sections}) if contest and credit else None)
    assert publications.prepare_request(path, digest, project, 1, OWNER, contest) == original
    target = int(original["id"])
    credits = [] if contest and not credit else [{"kind": "author", "handle": "creator"}]
    with connect() as db:
        initial = publications.review_detail(target, db, manager)
        assert initial["contributors"] == credits and initial["source"] == (contest or "")
        publications.review_decision(target, publications.Decision(decision="approve"), db, manager)
    for revision in (1, 2):
        path, digest, validated = package(f"Changed {revision}", '<!--ZOJ_META:{"note":"hello\\n출처 · Other"}-->body')
        validated["document"]["attribution"] = {"credits": [{"kind": "author", "name": "@impostor"}]}
        editor = dict(account_id="collaborator", handle="different")
        args = (path, digest, project, revision + 1, editor, target, revision)
        pending = updates.prepare_update(*args)
        assert updates.prepare_update(*args)["id"] == pending["id"]
        with connect() as db:
            preview = updates.detail(db, updates._find(db, pending["id"]))["problem"]
            assert preview["contributors"] == credits and preview["source"] == (contest or "")
            updates.decide(db, pending["id"], updates.Decision(decision="approve", expected_revision=revision), manager)
        published = client.get(f"/api/problems/{target}").json()
        assert published["title"] == f"Changed {revision}"
        assert published["source_label"] == contest and published["source"] == (contest or "")
        assert published["contributors"] == credits and published["note"] == "hello"
        if contest and credit:
            assert sorted(published["source_path"]["sections"], key=lambda s: s["code"]) == sections
    with connect() as db:
        assert db.execute("SELECT count(*) FROM problem_update_requests").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM publications WHERE source_id=?", (project,)).fetchone()[0] == 1


def test_multiple_contributors_keep_roles_and_identity_across_edits(fixture, monkeypatch):
    package, _, _ = fixture
    manager = SimpleNamespace(account_id="operator", permissions=ALL)
    project = "b" * 32
    path, digest, validated = package("First")
    monkeypatch.setattr(core_judge, "enabled", lambda: True)
    monkeypatch.setattr(core_judge, "validate_package", lambda stream: copy.deepcopy(validated))
    lookup = sso.call
    def account(action, body):
        if action == "contributors/search":
            assert body == {"prefix": "al"}
            return {"handles": ["alice", "alina"], "other": "private"}
        if action == "contributors/resolve":
            return {"accounts": {h: "id-" + h for h in body["handles"] if h in ("alice", "bob")}}
        return lookup(action, body)
    monkeypatch.setattr(sso, "call", account)
    assert source_registry.search("al") == {"handles": ["alice", "alina"]}
    def request(authors, reviewers):
        return publications.prepare_request(path, digest, project, 1, OWNER, "2026 HEPC", credit_author=True,
                                            author_handles=authors, reviewer_handles=reviewers)
    for authors, reviewers in [("creator", ""), ("nonmember", ""), ("alice", "bob,bob")]:
        with pytest.raises(HTTPException) as error:
            request(authors, reviewers)
        assert error.value.status_code == 422
    target = int(request("alice", "alice,bob")["id"])
    assert int(request("alice", "alice,bob")["id"]) == target
    with connect() as db:
        assert db.execute("SELECT count(*) FROM problem_credit_accounts").fetchone()[0] == 3
        assert db.execute("SELECT count(*) FROM problem_credits").fetchone()[0] == 4
        publications.review_decision(target, publications.Decision(decision="approve"), db, manager)
    path, digest, validated = package("Revised")
    pending = updates.prepare_update(path, digest, project, 2, OWNER, target, 1)
    with connect() as db:
        updates.decide(db, pending["id"], updates.Decision(decision="approve", expected_revision=1), manager)
        assert db.execute("SELECT count(*) FROM problem_credits").fetchone()[0] == 4
    monkeypatch.setattr(sso, "public_profiles", lambda ids: {"id-alice": {"handle": "renamed"}})
    result = TestClient(app).get(f"/api/problems/{target}").json()
    assert result["source"] == "2026 HEPC"
    assert result["contributors"] == [{"kind": "author", "handle": "creator"},
                                      {"kind": "author", "handle": "renamed"},
                                      {"kind": "reviewer", "handle": "renamed"},
                                      {"kind": "reviewer", "handle": "bob"}]


def test_old_notices_and_manager_credits_survive_package_updates(fixture):
    _, prepare, _ = fixture
    manager = SimpleNamespace(account_id="operator", permissions=ALL)
    def statement(text):
        return "<!--ZOJ_META:" + json.dumps({"note": "출처 · " + text}) + "-->body"
    with connect() as db:
        revisions.update_statement(db, 1, actor="manager", reason="legacy", expected_revision=1, changes={
            "statement": statement("Old source · 한국어 번역 및 편집 ZOJ"),
            "translations": {"en": {"title": "EN", "statement": statement("Old link · Formatting by ZOJ")}},
        })
    pending = prepare(expected=2)
    with connect() as db:
        updates.decide(db, pending["id"], updates.Decision(decision="approve", expected_revision=2), manager)
        saved = json.loads(revisions.ensure_current_revision(db, 1)["document"])["attribution"]
        assert saved["sources"] == {"ko": "Old source", "en": "Old link"}
        assert saved["credits"] == [{"kind": "ko_translation_edit", "name": "ZOJ"}]
    stale = prepare("Other", expected=3)
    saved["credits"].extend([{"kind": "reviewer", "name": "@writer"}, {"kind": "translator", "name": "@writer"}])
    with connect() as db:
        revisions.update_statement(db, 1, actor="manager", reason="credit", expected_revision=3,
                                   changes={"attribution": saved})
    with connect() as db, pytest.raises(HTTPException) as conflict:
        updates.decide(db, stale["id"], updates.Decision(decision="approve", expected_revision=3), manager)
    assert conflict.value.status_code == 409
    fresh = prepare("Other", expected=4)
    with connect() as db:
        updates.decide(db, fresh["id"], updates.Decision(decision="approve", expected_revision=4), manager)
        assert source_registry.load(db, json.loads(revisions.ensure_current_revision(db, 1)["document"])) == saved


def test_author_algorithm_selection_follows_approval_not_upload(fixture, monkeypatch, tmp_path):
    package, _, _ = fixture
    client = TestClient(app)
    reviewer = SimpleNamespace(account_id="operator", permissions=ALL)
    def tagged(project_tags, revision, target=None):
        path, _, validated = package('Problem')
        asset = dict(file="private/project.json", original_filename="editor-project.json",
                     category="package-files/package-resource")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("manifest.json", json.dumps({"assets": [asset]}))
            archive.writestr(asset["file"], json.dumps({"format": "zoj-editor-source-v1", "verified": True,
                             "document": {"info": {"tags": project_tags, "description": "secret"}}}))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        monkeypatch.setattr(core_judge, "enabled", lambda: True)
        monkeypatch.setattr(core_judge, "validate_package", lambda stream: copy.deepcopy(validated))
        if target:
            return updates.prepare_update(path, digest, "b" * 32, revision, OWNER, target, 1)
        return publications.prepare_request(path, digest, "b" * 32, revision, OWNER)

    def count(algorithm):
        return client.get("/api/problems", params={"algorithm": algorithm}).json()["total"]

    tagged(["동적계획법", "Dynamic Programming", "DP", "B.F.S.", "비공개 메모"], 1)
    with connect() as db:
        item = db.execute("SELECT * FROM publications WHERE status='pending'").fetchone()
        target = item["id"]
        assert "secret" not in item["document"] and "비공개" not in item["document"]
        assert json.loads(item["document"])["algorithm_ids"] == ["dp", "bfs"]
        assert count("dp") == 0
        publications.review_decision(target, publications.Decision(decision="approve"), db, reviewer)
    assert count("dp,bfs") == 1 and count("math") == 0
    assert client.get("/api/problems/random?algorithm=bfs").json()["id"] == str(target)
    pending = tagged(["Disjoint Set Union", "유니온 파인드", "세그먼트트리"], 2, target)
    assert count("dp") == 1 and count("dsu") == 0
    with connect() as db:
        proposal = updates.detail(db, db.execute("SELECT * FROM problem_update_requests WHERE id=?", (pending["id"],)).fetchone())
        assert "알고리즘 분류" in proposal["diff"]["sections"]
        assert "problems.content.update" in proposal["required_permissions"]
        updates.decide(db, pending["id"], updates.Decision(decision="approve", expected_revision=1), reviewer)
    assert count("dp") == count("math") == 0
    assert count("dsu,segment_tree") == 1
    assert [t["id"] for t in client.get(f"/api/problems/{target}").json()["algorithms"]] == ["dsu", "segment_tree"]
    assert client.get(f"/api/problems/{target}").json()["contributors"] == [{"kind": "author", "handle": "creator"}]


def test_unregistered_author_has_empty_update_history_but_cannot_submit(fixture, monkeypatch):
    monkeypatch.setattr(sso, "call", lambda action, body: None)
    identity = ("new@example.com", hashlib.sha256(b"").hexdigest())
    assert updates.author_requests(PROJECT, identity) == {"data": {"requests": [], "targets": []}}
    with pytest.raises(HTTPException) as failure:
        publications.publishing_account(identity[0])
    assert failure.value.status_code == 409
    assert failure.value.detail["code"] == "problems_handle_required"


def test_resubmission_history_is_scoped_and_keeps_both_actors(fixture, monkeypatch):
    from problems_service import management, operator_badges
    monkeypatch.setattr(operator_badges, "_operators", lambda: {"manager": "reviewer"})
    _, prepare, _ = fixture
    first = prepare("First")
    manager = SimpleNamespace(account_id="manager", permissions=ALL | {"problems.content.view", "problems.judge.view"})
    with connect() as db:
        updates.decide(db, first["id"], updates.Decision(decision="request_changes", expected_revision=1, note="제목 확인"), manager)
    second = prepare("Corrected", output=b"9\n")
    with connect() as db:
        updates.decide(db, second["id"], updates.Decision(decision="approve", expected_revision=1, note="확인"), manager)
    with connect() as db:
        revisions.update_statement(db, 1, expected_revision=2, changes={"title":"Later"}, actor="other", reason="정정")
    with connect() as db:
        assert updates.review_list(db,manager,status="all",problem_id=2)["data"]["total"] == 0
        assert updates.review_list(db,manager,status="all",target_problem_id=1)["data"]["total"] == 2
        view = updates.review_detail(second["id"],db,manager)["data"]
        assert view["current_revision"] == 3 and view["applied_revision"] == 2
        assert view["decisions"][0]["actor"]["username"] == "reviewer"
        assert view["diff"]["content_changed"] and view["diff"]["judge_changed"]
        assert {"field":"제목","before":"Original","after":"Corrected"} in view["changes"]
        assert {"field":"테스트 수정","indices":[1],"count":1} in view["changes"]
        row = management.history(1,db,manager)["data"]["items"][1]
        assert row["number"] == 2 and row["request_id"] == second["id"]
        assert row["submitted_by"]["username"] == "creator" and row["actor"]["username"] == "reviewer"
        assert management.history(1,db,manager,2)["data"]["changes"] == view["changes"]
        manager.permissions = {"problems.content.view"}
        assert "request_id" not in management.history(1,db,manager)["data"]["items"][1]
        assert "테스트" not in str(management.history(1,db,manager,2))
        manager.permissions = {"problems.judge.view"}
        assert "Original" not in str(management.history(1,db,manager,2))


def test_all_decisions_are_kept_on_the_same_request(fixture, monkeypatch):
    from problems_service import operator_badges
    monkeypatch.setattr(operator_badges, "_operators", lambda: {})
    _, prepare, _ = fixture
    proposal = prepare("Renamed")
    for decision, name in [("request_changes","a"), ("reject","b")]:
        with connect() as db:
            actor = SimpleNamespace(account_id=name, permissions=ALL)
            updates.decide(db, proposal["id"], updates.Decision(decision=decision, expected_revision=1, note=name), actor)
    with connect() as db:
        view = updates.review_detail(proposal["id"],db,actor)["data"]
        assert [(event["actor"]["account_id"],event["note"]) for event in view["decisions"]] == [("a","a"),("b","b")]
        assert view["changes"] == []


def test_approved_catalog_reuse_and_private_source_visibility(fixture, monkeypatch):
    from problems_service import source_selection
    package, _, _ = fixture
    manager = SimpleNamespace(account_id="operator", permissions=ALL)
    monkeypatch.setattr(core_judge, "enabled", lambda: True)
    path, digest, validated = package("Round one")
    monkeypatch.setattr(core_judge, "validate_package", lambda stream: copy.deepcopy(validated))

    def submit(project, **changes):
        return int(publications.prepare_request(path, digest, project * 32, 1, OWNER, credit_author=True, **changes)["id"])

    def approve(pid):
        with connect() as db:
            publications.review_decision(pid, publications.Decision(decision="approve"), db, manager)

    entries = [{"stage": "본선", "division": "Open", "code": "A"}, {"division": "Junior", "code": "B"}]
    first = submit("b", contest_title="Example Cup", source_url="https://example.org",
                   source_path=json.dumps({"entries": entries, "year": 2027}))
    with connect() as db:
        assert not source_selection.search(db, "Example", external_only=True)["sources"]
        pending = db.execute("SELECT source_id FROM problem_attributions WHERE source_id IS NOT NULL").fetchone()[0]
    with pytest.raises(HTTPException):
        submit("c", source_path=json.dumps({"source_id": pending}))
    approve(first)
    with connect() as db:
        found, = source_selection.search(db, "example", external_only=True)["sources"]
        assert found["series"] == "Example Cup" and found["year"] == 2027 and not found["hosted"]
        assert source_selection.search(db, "2027 EXAMPLE", external_only=True)["sources"] == [found]
    second = submit("c", source_path=json.dumps({"source_id": found["id"], "entries": [{"code": "C"}]}))
    approve(second)
    client = TestClient(app)
    detail = client.get(f"/api/problems/{first}").json()
    assert detail["source_label"] == "Example Cup 2027"
    assert {s["code"] for s in detail["source_path"]["sections"]} == {"A", "B"}
    params = {"series": detail["source_path"]["series_id"], "year": 2027}
    assert client.get("/api/problems", params=params).json()["total"] == 2
    assert client.get("/api/problems", params={**params, "division": "Junior"}).json()["total"] == 1
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM problem_sources WHERE title='Example Cup 2027'").fetchone()[0] == 1
    hosted = submit("d", contest_title="2026 Other Cup", contest_id=str(uuid4()))
    approve(hosted)
    with connect() as db:
        assert not source_selection.search(db, "Other Cup", external_only=True)["sources"]
        official, = source_selection.search(db, "Other Cup", external_only=False)["sources"]
    with pytest.raises(HTTPException):
        submit("e", source_path=json.dumps({"source_id": official["id"]}))
