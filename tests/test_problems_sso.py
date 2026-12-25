import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import AnyHttpUrl, SecretStr

from problems_service import auth, publications, sso
from problems_service.config import settings
from problems_service.main import app


SITE = "https://problems.zoj.kr"
ROUTE = "/api/auth/general"


def test_problems_uses_sso_for_every_account_operation(monkeypatch):
    calls = []
    identity = {
        "account_id": "shared-account-id", "email": "member@example.com",
        "display_name": "공통 표시 이름", "handle": None, "is_service_master": False,
    }

    def upstream(action, body):
        calls.append((action, body))
        if action == "access-token/introspect":
            return identity
        if action == "session":
            assert body["session_token"] in ("browser-cookie", "other-cookie")
            return {**identity, "account_id": "other-account-id" if body["session_token"] == "other-cookie" else identity["account_id"], "access_token": "scoped-sso-token"}
        if action == "profile":
            identity["handle"] = body["handle"]
            return identity
        if action == "logout":
            return {"revoked": True}
        if action == "accounts/by-email":
            return identity
        assert False, action

    def no_legacy(*args, **kwargs):
        raise AssertionError("legacy Contest identity used in SSO mode")

    monkeypatch.setattr(settings, "sso_api_url", AnyHttpUrl("https://sso.zoj.kr/api"))
    monkeypatch.setattr(settings, "site_origin", SITE)
    monkeypatch.setattr(sso, "call", upstream)
    monkeypatch.setattr(auth.httpx, "get", no_legacy)
    client = TestClient(app, base_url=SITE)
    same = {"Origin": SITE}
    assert client.post(ROUTE + "/problems-sso", headers=same).status_code == 401
    client.cookies.set(sso.COOKIE, "browser-cookie")
    assert client.post(ROUTE + "/problems-sso").status_code == 403
    restore = client.post(ROUTE + "/problems-sso", headers=same)
    assert restore.json()["data"]["access_token"] == "scoped-sso-token"
    assert "browser-cookie" not in restore.text
    assert calls == [("session", {"session_token": "browser-cookie", "issue_access_token": True})]
    bearer = {**same, "Authorization": "Bearer scoped-sso-token"}
    assert client.get(ROUTE + "/problems-id", headers=bearer).json()["data"]["handle"] is None
    client.cookies.set(sso.COOKIE, "other-cookie")
    assertion = client.put(ROUTE + "/problems-id", headers=bearer, json={"handle": "unified.id"})
    assert assertion.status_code == 401 and identity["handle"] is None
    client.cookies.set(sso.COOKIE, "browser-cookie")
    registered = client.put(ROUTE + "/problems-id", headers=bearer, json={"handle": "unified.id"})
    assert registered.json()["data"]["handle"] == "unified.id"
    assert publications.publishing_account(identity["email"])["handle"] == "unified.id"
    logout = client.post(ROUTE + "/problems-logout", headers=same)
    assert logout.json()["data"]["revoked"]
    assert "Max-Age=0" in logout.headers["Set-Cookie"]


def test_sso_identity_failure_does_not_fall_back_to_contest(monkeypatch):
    monkeypatch.setattr(settings, "sso_api_url", AnyHttpUrl("https://sso.zoj.kr/api"))

    def unavailable(*args, **kwargs):
        raise HTTPException(503, detail="SSO unavailable")

    monkeypatch.setattr(sso, "call", unavailable)
    client = TestClient(app)
    response = client.get(ROUTE + "/problems-id", headers={"Authorization": "Bearer old-token"})
    assert response.status_code == 503


def test_active_problems_bearer_and_restore_report_sso_suspension(monkeypatch):
    subject = {"account_id": "shared-account-id", "handle": "test_user", "is_service_master": True}
    reason = "서비스 이용 규정 확인 중입니다."
    state = {"suspended": False}
    calls = []

    def upstream(url, **kwargs):
        assert url.startswith("https://sso.zoj.kr/api/services/problems/")
        calls.append(url.rsplit("/", 1)[-1])
        if not state["suspended"]:
            return httpx.Response(200, json={"data": subject})
        return httpx.Response(401, json={"error": {"code": "account_suspended", "details": {"reason": reason}}})

    monkeypatch.setattr(settings, "sso_api_url", AnyHttpUrl("https://sso.zoj.kr/api"))
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr("problems-sso-test-secret" * 2))
    monkeypatch.setattr(settings, "site_origin", SITE)
    monkeypatch.setattr(sso.httpx, "post", upstream)
    client = TestClient(app, base_url=SITE)
    bearer = {"Authorization": "Bearer shared-access-token"}
    response = client.get(ROUTE + "/problems-id", headers=bearer)
    assert response.json()["data"]["is_service_master"] is True
    subject.update(avatar_emoji="🐧", avatar_url="https://sso.zoj.kr/api/public/avatars/test/photo.webp")
    subject["is_service_master"] = False
    response = client.get(ROUTE + "/problems-id", headers=bearer)
    assert response.json()["data"]["is_service_master"] is False
    assert response.json()["data"]["avatar_emoji"] == "🐧"
    assert response.json()["data"]["avatar_url"] == subject["avatar_url"]

    state["suspended"] = True
    client.cookies.set(sso.COOKIE, "old-browser-cookie")
    expected = {"code": "account_suspended", "message": "계정이 정지되었습니다.", "details": {"reason": reason}}
    for response in (
        client.get(ROUTE + "/problems-id", headers=bearer),
        client.post(ROUTE + "/problems-sso", headers={"Origin": SITE}),
    ):
        assert response.status_code == 401
        assert response.json()["detail"] == expected
    assert calls == ["introspect", "introspect", "introspect", "session"]
