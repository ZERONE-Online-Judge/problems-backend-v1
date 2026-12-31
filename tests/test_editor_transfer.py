import base64
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile
from io import BytesIO

from pydantic import SecretStr
import pytest

from problems_service import publications, publication_updates, sso
from problems_service.auth import require_problems_user
from problems_service.config import settings
from problems_service.db import connect
from problems_service.main import app
from test_management import BASE, setup
from test_package_changes import native

PATH = "/api/editor/problems/export"
KEY = "test-problems-transfer-credential-" + "z" * 32


@pytest.fixture
def bridge(setup, monkeypatch, tmp_path):
    client, actor, *_ = setup
    monkeypatch.setattr(settings, "editor_secret", SecretStr(KEY))
    monkeypatch.setattr(publications, "publishing_account", lambda email: {"account_id": email.split("@")[0]})
    monkeypatch.setattr(publication_updates, "author_access", lambda author: actor)
    revision, _ = native(tmp_path, label="Editor")
    with connect() as db:
        db.execute("UPDATE publications SET source_kind='editor',digest=?,document=?,judge_spec=? WHERE id=1",
                   (revision["digest"], revision["document"], revision["judge_spec"]))
    return client, actor


def fetch(client, token, account="manager"):
    email = base64.urlsafe_b64encode((account+"@example.com").encode()).decode().rstrip("=")
    stamp, nonce, digest = str(int(time.time())), uuid4().hex, hashlib.sha256(token.encode()).hexdigest()
    signed = "\n".join(["zoj-editor-problems-v1", "POST", PATH, stamp, nonce, email, digest])
    return client.post(PATH, content=token, headers={
        "Authorization": "", "X-Editor-Content-Sha256": digest, "X-Editor-Nonce": nonce,
        "X-Editor-Signature": hmac.new(KEY.encode(), signed.encode(), hashlib.sha256).hexdigest(),
        "X-Editor-Identity": email, "X-Editor-Timestamp": stamp})


def test_operator_transfer_is_single_use_owner_bound_and_rechecked(bridge):
    client, actor = bridge
    def issue():
        return client.post(BASE + "/editor-transfer", json={"kind": "published", "reference": "1"})
    token = issue().json()["data"]["token"]
    assert client.post(PATH, content=token).status_code == 401
    assert fetch(client, token, "other").status_code == 403
    actor["permissions"].remove("problems.judge.view")
    assert issue().status_code == fetch(client, token).status_code == 403
    actor["permissions"].add("problems.judge.view")
    response = fetch(client, token)
    assert response.status_code == 200
    assert response.headers["X-ZOJ-Source"] == "published" and response.headers["X-ZOJ-Revision"] == "1"
    assert response.headers["X-ZOJ-Workspace"] == "managed"
    with ZipFile(BytesIO(response.content)) as archive:
        assert json.loads(archive.read("manifest.json"))["problem"]["title"] == "Editor"
    assert fetch(client, token).status_code == 403
    expired = issue().json()["data"]["token"]
    path = settings.data_dir / "editor-transfers" / hashlib.sha256(expired.encode()).hexdigest()
    path.write_text(json.dumps({**json.loads(path.read_text()), "expires":0}))
    assert fetch(client, expired).status_code == 403


def test_pending_review_needs_both_permissions_and_uses_candidate(bridge):
    client, actor = bridge
    with connect() as db:
        db.execute("UPDATE publications SET status='pending'")
        expected = db.execute("SELECT digest FROM publications").fetchone()[0]
    def issue():
        return client.post(BASE + "/editor-transfer", json={"kind":"review","reference":"1"})
    assert issue().status_code == 403
    actor["permissions"].add("problems.review.view")
    response = fetch(client, issue().json()["data"]["token"])
    assert response.headers["X-ZOJ-Source"] == "review"
    assert hashlib.sha256(response.content).hexdigest() == expected


def test_editor_export_tracks_backfilled_tags_without_rewriting_the_judging_revision(bridge):
    from problems_service.native_editor import encoded
    client, _ = bridge

    def export():
        token = client.post(BASE + "/editor-transfer", json={"kind": "published", "reference": "1"}).json()["data"]["token"]
        with ZipFile(BytesIO(fetch(client, token).content)) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            asset = next(a for a in manifest["assets"] if a["original_filename"] == "editor-project.json")
            snapshot = json.loads(archive.read(asset["file"]))
            assert snapshot["document"] == snapshot["source_document"]
            assert snapshot["document_hash"] == hashlib.sha256(encoded(snapshot["document"])).hexdigest()
            return snapshot["document"]["info"].get("tags", [])

    assert export() == []
    with connect() as db:
        db.execute("UPDATE publications SET document=json_set(document,'$.algorithm_ids',json_array('implementation'))")
    assert export() == ["구현"]
    with connect() as db:
        assert db.execute("SELECT count(*) FROM problem_revisions").fetchone()[0] == 1
        assert "algorithm_ids" not in json.loads(db.execute("SELECT document FROM problem_revisions").fetchone()[0])


def test_author_can_only_import_own_published_problem(bridge):
    client, _ = bridge
    url = "/api/problems/1/editor-transfer"
    user = SimpleNamespace(account_id="other")
    app.dependency_overrides[require_problems_user] = lambda: user
    try:
        assert client.post(url).status_code == 403
        user.account_id = "author"
        token = client.post(url).json()["token"]
        result = fetch(client, token, "author")
        assert result.status_code == 200 and "X-ZOJ-Workspace" not in result.headers
        with connect() as db:
            db.execute("UPDATE publications SET source_kind='contest'")
        assert client.post(url).status_code == 403
    finally:
        del app.dependency_overrides[require_problems_user]


def test_update_review_exports_pending_revision_not_published_version(bridge):
    client, actor = bridge
    actor["permissions"].add("problems.review.view")
    with connect() as db:
        current = publication_updates.revisions.ensure_current_revision(db, 1)
        body = b"candidate"
        checksum = hashlib.sha256(body).hexdigest()
        publications.archive_path(checksum).write_bytes(body)
        key = uuid4().hex
        db.execute("""INSERT INTO problem_update_requests
           (id,problem_id,base_revision_id,base_revision,source_problem_id,source_revision,digest,
            author_id,author_name,title,document,judge_spec,created_at)
            VALUES (?,1,?,1,?,7,?,'author','author','candidate','{}','{}','now')""",
            (key, current["id"], uuid4().hex, checksum))
    token = client.post(BASE+"/editor-transfer",json={"kind":"revision","reference":key}).json()["data"]["token"]
    response = fetch(client, token)
    assert response.content == body
    assert response.headers["X-ZOJ-Revision"] == "7"


def test_parallel_redemption_only_streams_once(bridge):
    from concurrent.futures import ThreadPoolExecutor
    client, _ = bridge
    token = client.post(BASE+"/editor-transfer",json={"kind":"published","reference":"1"}).json()["data"]["token"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda _: fetch(client, token).status_code, range(2)))
    assert sorted(statuses) == [200,403]


@pytest.mark.parametrize("source_kind, handle", [("editor", "admin"), ("editor", "user"), ("contest", "user")])
def test_manage_published_problem_from_list(bridge, source_kind, handle):
    client, actor = bridge
    with connect() as db:
        db.execute("UPDATE publications SET source_kind=?, author_name=?", (source_kind, handle))
    def search(query):
        return client.get(BASE, params={"q": query, "limit": 20}).json()["data"]
    assert search("")["total"] == search("@" + handle.upper())["total"] == 1
    assert search("@unknown")["total"] == search("@%")["total"] == 0
    row = search("1")["items"][0]
    assert row["author_name"] == handle
    payload = {"kind": "published", "reference": row["id"], "expected_revision": row["revision"]}
    url = BASE + "/editor-transfer"
    assert client.post(url, json={**payload, "expected_revision": 2}).status_code == 409
    token = client.post(url, json=payload).json()["data"]["token"]
    assert fetch(client, token).headers["X-ZOJ-Workspace"] == "managed"
    actor["permissions"] = {"problems.content.view", "problems.judge.view"}
    assert client.post(url, json=payload).status_code == 403
