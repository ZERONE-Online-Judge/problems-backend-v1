import httpx
from fastapi import HTTPException

from .auth import upstream_failure
from .config import settings


def request(path, method="GET", *, timeout=15, **kwargs):
    token = settings.judge_token.get_secret_value() if settings.judge_token else ""
    if len(token) < 32:
        raise upstream_failure()
    try:
        response = httpx.request(
            method,
            str(settings.judge_api).rstrip("/") + "/internal/problems" + path,
            headers={"Authorization": "Bearer " + token, **kwargs.pop("headers", {})},
            timeout=httpx.Timeout(timeout, connect=5), trust_env=False, follow_redirects=False,
            **kwargs,
        )
    except httpx.HTTPError:
        raise upstream_failure()
    if 400 <= response.status_code < 500 and response.status_code not in (401, 403, 429):
        try:
            error = response.json()["error"]
        except (ValueError, KeyError, TypeError):
            error = {}
        if not isinstance(error, dict):
            error = {}
        raise HTTPException(response.status_code, detail={
            "code": error.get("code", "invalid_request"),
            "message": error.get("message", "ZOJ 연동 요청을 처리하지 못했습니다."),
        })
    if not response.is_success:
        raise upstream_failure()
    try:
        return response.json()["data"]
    except (ValueError, KeyError, TypeError):
        raise upstream_failure()
