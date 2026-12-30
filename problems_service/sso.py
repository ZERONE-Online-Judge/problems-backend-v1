"""Service-side ZOJ SSO client for Problems."""
import httpx
from fastapi import HTTPException

from .config import settings


COOKIE = "zoj_identity"


def enabled():
    return settings.sso_api_url is not None


def call(action, body):
    secret = settings.sso_client_secret
    if not enabled() or secret is None or len(secret.get_secret_value()) < 32:
        raise HTTPException(503, detail="ZOJ SSO 연결이 설정되지 않았습니다.")
    try:
        response = httpx.post(
            str(settings.sso_api_url).rstrip("/") + "/services/problems/" + action,
            json=body,
            headers={"Authorization": "Bearer " + secret.get_secret_value()},
            timeout=0.6 if action in {"operator-badges", "public-profiles"} else 5, trust_env=False, follow_redirects=False,
        )
        data = response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, detail="ZOJ SSO에 연결할 수 없습니다.")
    if not isinstance(data, dict):
        raise HTTPException(503, detail="ZOJ SSO 응답을 읽을 수 없습니다.")
    if not response.is_success:
        if action == "protection" and response.status_code in (403, 429):
            error = data.get("error")
            if isinstance(error, dict) and error.get("code") in {"verification_required", "verification_failed", "rate_limited"}:
                raise HTTPException(response.status_code, detail=error)
        if response.status_code == 403 and action == "admin-access":
            raise HTTPException(403, detail="문제집 관리 권한이 없습니다.")
        if response.status_code == 401:
            error = data.get("error")
            if isinstance(error, dict) and error.get("code") == "account_suspended":
                details = error.get("details")
                reason = details.get("reason") if isinstance(details, dict) else None
                raise HTTPException(401, detail={
                    "code": "account_suspended", "message": "계정이 정지되었습니다.",
                    "details": {"reason": reason} if isinstance(reason, str) else {},
                })
            raise HTTPException(401, detail="다시 로그인해 주세요.")
        if response.status_code == 404:
            raise HTTPException(404, detail="ZOJ 계정을 찾을 수 없습니다.")
        if response.status_code in (409, 422):
            error = data.get("error") or data.get("detail") or {}
            detail = error if isinstance(error, dict) else {"message": str(error)}
            raise HTTPException(response.status_code, detail=detail)
        raise HTTPException(503, detail="ZOJ SSO 요청을 완료할 수 없습니다.")
    if not isinstance(data.get("data"), dict):
        raise HTTPException(503, detail="ZOJ SSO 응답을 읽을 수 없습니다.")
    return data["data"]


def public_profiles(account_ids):
    """Fetch one page of optional identity decorations, without blocking a board on SSO failure."""
    ids = sorted({uid for uid in account_ids if uid})
    if not ids or not enabled():
        return {}
    try:
        profiles = call("public-profiles", {"account_ids": ids}).get("profiles")
    except HTTPException:
        return {}
    return profiles if isinstance(profiles, dict) else {}
