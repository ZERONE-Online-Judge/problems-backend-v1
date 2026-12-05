import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from problems_service import auth, management, rejudging, submissions
from problems_service.config import settings
from problems_service.db import connect
from problems_service.judge_catalog import ACTIVE_LANGUAGES
from problems_service.main import app


@pytest.mark.parametrize("language", ACTIVE_LANGUAGES)
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_all_profiles_enforce_actual_utf8_bytes_before_database(language, delta):
    text = "한" * (submissions.CODE_LIMIT // 3) + "x" * (1 + delta)
    assert len(text.encode()) == submissions.CODE_LIMIT + delta
    body = submissions.Source(language=language, source_code=text)
    class DatabaseReached(Exception):
        pass
    class Database:
        def execute(self, *_):
            raise DatabaseReached
    if delta > 0:
        with pytest.raises(HTTPException) as error:
            submissions.submit(1, body, Database(), None)
        assert error.value.status_code == 422
    else:
        with pytest.raises(DatabaseReached):
            submissions.submit(1, body, Database(), None)


def test_invalid_unicode_is_422_before_rows_or_dispatch(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    async def idle(stop):
        await stop.wait()
    for module in (submissions, management, rejudging):
        monkeypatch.setattr(module, "dispatch", idle)
    app.dependency_overrides[auth.require_problems_user] = lambda: auth.ProblemsUser(account_id="synthetic")
    try:
        with TestClient(app) as browser:
            body = json.dumps({"language": "cpp17", "source_code": "\ud800"}).encode()
            response = browser.post("/api/problems/1/submissions", content=body,
                                    headers={"content-type": "application/json"})
            assert response.status_code == 422, response.text
            error = response.json()["detail"][0]
            assert error["type"] == "string_unicode"
            assert error["loc"] == ["body", "source_code"]
            assert "input" not in error
            with connect() as db:
                assert db.execute("SELECT COUNT(*) FROM submissions").fetchone()[0] == 0
    finally:
        app.dependency_overrides.pop(auth.require_problems_user, None)
