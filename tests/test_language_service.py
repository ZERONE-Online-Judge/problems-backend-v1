import json

from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
import pytest
from zoj_lsp_auth import ANALYSIS_PROFILE_IDS, verify_ticket

from problems_service import auth, language_service
from problems_service.config import Config, settings
from problems_service.db import connect
from problems_service.judge_catalog import ACTIVE_LANGUAGES, CATALOG_DIGEST
from problems_service.main import app
from test_revisions import problem

KEY = "problems-lsp-signing-key-" + "x" * 32
ORIGIN = "https://problems.zoj.kr"
HEADERS = {"Origin": ORIGIN, "Authorization": "Bearer own"}
PATH = "/api/problems/1/language-service/session"


@pytest.fixture
def browser(problem, monkeypatch):
    monkeypatch.setattr(settings, "lsp_enabled", True)
    monkeypatch.setattr(settings, "lsp_signing_key", SecretStr(KEY))
    monkeypatch.setattr(settings, "lsp_ws_url", "wss://lsp.zoj.kr/lsp/ws")
    def identify(request: Request):
        if request.headers.get("authorization") != "Bearer own":
            raise HTTPException(401, "ZOJ에 로그인해 주세요.")
        return auth.ProblemsUser(account_id="account-1", handle="own")
    monkeypatch.setitem(app.dependency_overrides, auth.require_problems_user, identify)
    return TestClient(app)


def test_only_ticket_not_source_or_job_is_created_and_renewal_is_bound(browser):
    with connect() as db:
        before = db.execute("SELECT count(*) FROM submissions").fetchone()[0]
    first = browser.post(PATH, headers=HEADERS, json={"profileId": "python311"})
    assert first.status_code == 200, first.text
    data = first.json()
    claims = verify_ticket(data["ticket"], {"problems": KEY}, origin=ORIGIN, expected_catalog_digest=CATALOG_DIGEST)
    assert claims.sub == "account-1" and claims.context == "problems:problem:1"
    assert claims.profile_id == "python311"
    assert data["documentUri"] == claims.document_uri("Main.py")
    assert "no-store" in first.headers["cache-control"]
    renewed = browser.post(PATH, headers=HEADERS, json={"profileId": "python311", "sessionId": claims.session_id})
    again = verify_ticket(renewed.json()["ticket"], {"problems": KEY}, origin=ORIGIN)
    assert again.principal == claims.principal and again.jti != claims.jti
    with connect() as db:
        assert db.execute("SELECT count(*) FROM submissions").fetchone()[0] == before


def test_auth_approved_visibility_language_and_revocation_rechecked(browser):
    assert browser.post(PATH, headers={"Origin": ORIGIN}, json={"profileId": "python311"}).status_code == 401
    assert browser.post(PATH, headers=HEADERS | {"Authorization": "Bearer expired"}, json={"profileId": "python311"}).status_code == 401
    assert browser.post(PATH, headers=HEADERS | {"Origin": "https://evil.example"}, json={"profileId": "python311"}).status_code == 403
    for language in ("legacy.cpp17", "cpp17", "unknown"):
        assert browser.post(PATH, headers=HEADERS, json={"profileId": language}).status_code == 422
    assert browser.post(PATH.replace("/1/", "/987/"), headers=HEADERS, json={"profileId": "python311"}).status_code == 404
    minted = browser.post(PATH, headers=HEADERS, json={"profileId": "python311"}).json()
    with connect() as db:
        db.execute("UPDATE publications SET status='pending' WHERE id=1")
    assert browser.post(PATH, headers=HEADERS, json={"profileId": "python311", "sessionId": minted["sessionId"]}).status_code == 404


def test_disabled_readonly_and_bounded_selector_body(browser, monkeypatch):
    monkeypatch.setattr(settings, "lsp_enabled", False)
    assert browser.post(PATH, headers=HEADERS, json={"profileId": "python311"}).status_code == 503
    monkeypatch.setattr(settings, "lsp_enabled", True)
    for body in ({"profileId": "python311", "sessionId": "../secret"}, {"profileId": "python311", "source": "private"}, {"profileId": True}, []):
        assert browser.post(PATH, headers=HEADERS, json=body).status_code == 422
    assert browser.post(PATH, headers=HEADERS | {"Content-Type": "application/json"}, content='{"source":"' + 'x' * 4096 + '"}').status_code == 413
    assert browser.post(PATH, headers=HEADERS, content="x").status_code == 415
    monkeypatch.setattr(language_service, "can_judge", lambda *_: False)
    assert browser.post(PATH, headers=HEADERS, json={"profileId": "python311"}).status_code == 403


def test_enabled_configuration_requires_dedicated_key_and_secure_fixed_url():
    common = dict(LSP_ENABLED=True, LSP_SIGNING_KEY=KEY, LSP_WS_URL="wss://lsp.zoj.kr/lsp/ws")
    assert Config(**common).lsp_enabled
    for changes in [dict(LSP_SIGNING_KEY="short"), dict(LSP_WS_URL="wss://lsp.zoj.kr/lsp/ws?token=a"),
                    dict(sso_client_secret=KEY, sso_api_url="https://sso.zoj.kr/api")]:
        with pytest.raises(ValidationError):
            Config(**(common | changes))


def test_only_shared_first_stage_analysis_profiles_mint_tickets_without_reducing_submission_languages(browser):
    with connect() as db:
        document = json.loads(db.execute("SELECT document FROM publications WHERE id=1").fetchone()[0])
        document["languages"] = list(ACTIVE_LANGUAGES)
        db.execute("UPDATE publications SET document=? WHERE id=1", (json.dumps(document),))
    for profile in ACTIVE_LANGUAGES:
        response = browser.post(PATH, headers=HEADERS, json={"profileId": profile})
        assert response.status_code == (200 if profile in ANALYSIS_PROFILE_IDS else 422), response.text
        if profile not in ANALYSIS_PROFILE_IDS:
            assert response.json()["detail"]["code"] == "language_service_profile_unsupported"
    with connect() as db:
        stored = json.loads(db.execute("SELECT document FROM publications WHERE id=1").fetchone()[0])
        assert set(stored["languages"]) == set(ACTIVE_LANGUAGES) and len(ACTIVE_LANGUAGES) == 22


def test_template_lsp_auth_account_renewal_and_no_problem_context(browser, monkeypatch):
    path = "/api/auth/general/problems-template-lsp"
    headers = {"Origin": ORIGIN, "X-ZOJ-Account": "owner"}
    calls = []

    def lookup(action, body):
        calls.append((action, body))
        if len(calls) > 2:
            raise HTTPException(401)
        return {"account_id": "owner"}

    monkeypatch.setattr(language_service.sso, "call", lookup)
    selector = {"profileId": "c99"}
    assert browser.post(path, headers=HEADERS, json=selector).status_code == 401
    browser.cookies.set(language_service.sso.COOKIE, "current")
    assert browser.post(path, headers={"Origin": "https://other.invalid"}, json=selector).status_code == 403
    for extra in ({"profileId": "bad"}, {"source": "private"}, {"sessionId": "not-an-id"}):
        assert browser.post(path, headers=headers, json=selector | extra).status_code == 422
    assert not calls
    result = browser.post(path, headers=headers, json=selector)
    assert result.status_code == 200
    assert "no-store" in result.headers["cache-control"]
    claims = verify_ticket(result.json()["ticket"], {"problems": KEY}, origin=ORIGIN,
                           expected_catalog_digest=CATALOG_DIGEST)
    assert claims.profile_id == "c99" and claims.sub == "owner"
    assert claims.context == "problems:account:template"
    assert result.json()["documentUri"].endswith("/Main.c")
    selector["sessionId"] = claims.session_id
    renewed = browser.post(path, headers=headers, json=selector)
    assert renewed.json()["sessionId"] == claims.session_id
    assert browser.post(path, headers=headers, json=selector).status_code == 401
    assert calls == [("template-access", {"session_token": "current"})] * 3
    monkeypatch.setattr(language_service.sso, "call", lambda *_: {"account_id": "changed"})
    assert browser.post(path, headers=headers, json=selector).status_code == 403
    monkeypatch.setattr(settings, "lsp_enabled", False)
    assert browser.post(path, headers=headers, json=selector).status_code == 503
