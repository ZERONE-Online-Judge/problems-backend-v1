import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from problems_service.config import Config
from problems_service.main import app


def production(**changes):
    values = {
        "env": "production", "sso_api_url": "http://10.10.10.101:8180/api",
        "sso_client_secret": "sso-problems-production-fixture-secret",
        "core_judge_api_url": "https://10.10.10.101:6443/api",
        "core_judge_token": "judge-problems-production-fixture-secret",
        "editor_secret": "editor-problems-production-fixture-secret",
        "core_admin_token": "admin-problems-production-fixture-secret",
        "site_origin": "https://problems.zoj.kr", "public_api": "https://problems.zoj.kr/problems-api",
        "sso_cookie_secure": True, "sso_cookie_domain": ".zoj.kr", "cors_origins": "https://problems.zoj.kr",
    }
    return Config(**(values | changes))


def test_production_accepts_private_core_routes_and_public_https_urls():
    config = production()
    assert config.sso_api_url.host == "10.10.10.101"
    assert config.core_judge_api_url.host == "10.10.10.101"
    assert config.site_origin == "https://problems.zoj.kr"


@pytest.mark.parametrize("changes", [
    {"sso_api_url": None, "sso_client_secret": None},
    {"core_judge_api_url": None, "core_judge_token": None},
    {"core_judge_api_url": "http://10.10.10.101:8182/api"},
    {"core_judge_ca_file": "/this-ca-file-does-not-exist.crt"},
    {"core_admin_token": None}, {"editor_secret": "short"},
    {"core_admin_token": "sso-problems-production-fixture-secret"},
    {"site_origin": "http://problems.zoj.kr"}, {"site_origin": "https://problems.zoj.kr/path"},
    {"public_api": "http://problems.zoj.kr/problems-api"},
    {"sso_cookie_secure": False}, {"sso_cookie_domain": ".other.test"},
    {"cors_origins": "*"}, {"cors_origins": "https://elsewhere.zoj.kr"},
])
def test_production_fails_before_starting_with_missing_or_unsafe_integrations(changes):
    with pytest.raises(ValidationError):
        production(**changes)


@pytest.mark.parametrize("changes", [
    {"sso_api_url": "https://sso.zoj.kr/api"},
    {"sso_client_secret": "a" * 32},
    {"sso_api_url": "https://sso.zoj.kr/wrong", "sso_client_secret": "a" * 32},
    {"sso_api_url": "https://user:pass@sso.zoj.kr/api", "sso_client_secret": "a" * 32},
])
def test_partial_sso_configuration_is_rejected_in_development_too(changes):
    with pytest.raises(ValidationError):
        Config(**changes)
    assert Config().env == "development"


def test_anonymous_auth_failures_and_logout_are_not_cached():
    client = TestClient(app)
    for method, path in (("POST", "problems-sso"), ("POST", "problems-logout"), ("GET", "problems-id")):
        response = client.request(method, "/api/auth/general/" + path)
        assert response.status_code in {401, 403, 503}
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["x-content-type-options"] == "nosniff"


def test_production_http_only_role_requires_explicit_schema_signature():
    with pytest.raises(ValidationError):
        production(process_role='api')
    assert production(process_role='api', schema_signature='a' * 64).process_role == 'api'
