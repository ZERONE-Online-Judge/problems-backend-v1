import concurrent.futures

import pytest
from fastapi.testclient import TestClient

from problems_service.auth import ProblemsUser, fetch_identity
from problems_service.background import verify_database
from problems_service.config import settings
from problems_service.db import connect, init_db
from problems_service.main import app
from problems_service.workspace import init_workspace


DRAFT = "/api/problems/1/draft"
PREFS = "/api/me/practice-settings"
CATALOG = "/api/me/catalog-settings"
PAYLOAD = {"language": "cpp17", "code": "  한글\n", "revision": 0}


@pytest.fixture
def clients(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    init_db()
    init_workspace()
    assert (settings.data_dir / "practice.sqlite3").stat().st_mode & 0o077 == 0
    with connect() as db:
        for n, status in enumerate(["approved", "approved", "pending"], 1):
            db.execute("""INSERT INTO publications
                (id,source_kind,source_id,source_revision,digest,author_id,author_name,title,document,judge_spec,status,requested_at)
                VALUES (?,'editor',?,1,?,'writer','same','title','{}','{}',?,'test')""", (n, str(n), str(n), status))
    guest = TestClient(app)
    for path in (DRAFT, PREFS, CATALOG):
        assert guest.get(path).status_code == 401
        assert guest.put(path, json=PAYLOAD).status_code == 401

    from problems_service.auth import Credential

    def identity(credential: Credential):
        return ProblemsUser(account_id=credential.credentials.split("-")[0], handle="same")

    monkeypatch.setitem(app.dependency_overrides, fetch_identity, identity)
    return [TestClient(app, headers={"Authorization": "Bearer " + token})
            for token in ("alice-pc", "alice-mobile", "bob")]


def test_draft_private_durable_and_conflict_safe(clients):
    pc, phone, other = clients
    schema = verify_database()
    assert pc.get(DRAFT).json()["revision"] == 0
    assert pc.put(DRAFT, json=PAYLOAD).json() == {"revision": 1}
    assert pc.put(DRAFT, json=PAYLOAD).json() == {"revision": 1}
    init_workspace()
    assert (settings.data_dir / "practice.sqlite3").stat().st_mode & 0o077 == 0
    read = phone.get(DRAFT)
    assert read.json() == PAYLOAD | {"revision": 1}
    assert read.headers["cache-control"] == "private, no-store"
    assert other.get(DRAFT).json()["code"] == ""
    assert phone.get("/api/problems/2/draft").json()["code"] == ""
    assert other.put(DRAFT, json=PAYLOAD | {"code": "other"}).status_code == 200
    assert phone.put(DRAFT, json=PAYLOAD | {"code": "stale"}).status_code == 409
    assert pc.get(DRAFT).json()["code"] == PAYLOAD["code"]
    assert pc.put(DRAFT, json=PAYLOAD | {"code": "", "revision": 1}).json() == {"revision": 2}
    assert phone.get(DRAFT).json()["code"] == ""
    assert other.get(DRAFT).json()["code"] == "other"
    assert verify_database() == schema
    with connect() as db:
        assert db.execute("SELECT count(*) FROM submissions").fetchone()[0] == 0


def test_simultaneous_saves_never_overwrite_another_device(clients):
    def save(n):
        return clients[n].put(DRAFT, json=PAYLOAD | {"code": str(n)}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(save, range(2)))
    assert sorted(statuses) == [200, 409]
    assert clients[0].get(DRAFT).json()["code"] == str(statuses.index(200))


def test_draft_validation(clients):
    pc = clients[0]
    for patch in ({"account_id": "alice"}, {"language": "unknown"}, {"code": "한" * 350000}, {"revision": -1}):
        assert pc.put(DRAFT, json=PAYLOAD | patch).status_code == 422
    assert pc.put("/api/problems/3/draft", json=PAYLOAD).status_code == 404
    assert pc.get("/api/problems/3/draft").status_code == 404


def test_practice_preferences_private_and_versioned(clients):
    pc, phone, other = clients
    defaults = pc.get(PREFS).json()
    assert defaults["revision"] == 0 and defaults["code_public"] is False
    body = dict(defaults, code_public=True, accepted_only=True, statement_language="en",
                editor_height=380, layout={"ratio": 47, "statementHeight": 360}, templates={"cpp17": "fast"})
    assert pc.put(PREFS, json=body).json() == {"revision": 1}
    assert phone.get(PREFS).json() == dict(body, revision=1)
    assert other.get(PREFS).json() == defaults
    assert phone.put(PREFS, json=defaults).status_code == 409
    for patch in ({"account_id": "bob"}, {"editor_font": 71}, {"code_public": "false"}, {"templates": {"no": "fast"}}):
        assert pc.put(PREFS, json=body | patch).status_code == 422


def test_catalog_size_is_private_and_independent_of_editor_settings(clients):
    pc, phone, other = clients
    defaults = {"revision": 0, "page_size": 20}
    assert pc.get(CATALOG).json() == defaults
    original = pc.get(PREFS).json()
    for rev, size in enumerate((10, 30, 50, 100, 20)):
        value = {"revision": rev, "page_size": size}
        assert pc.put(CATALOG, json=value).json() == {"revision": rev + 1}
        assert pc.put(CATALOG, json=value).json() == {"revision": rev + 1}
        init_workspace()
        assert phone.get(CATALOG).json() == dict(value, revision=rev + 1)
    assert other.get(CATALOG).json() == defaults
    assert phone.get(PREFS).json() == original
    assert phone.put(CATALOG, json=dict(defaults, page_size=50)).status_code == 409
    for patch in ({"account_id": "bob"}, {"page_size": 0}, {"page_size": 15}, {"page_size": 101}, {"page_size": "20"}):
        assert pc.put(CATALOG, json=defaults | patch).status_code == 422
