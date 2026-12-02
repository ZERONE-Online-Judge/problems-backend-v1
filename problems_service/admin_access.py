"""Recheck the forwarded real SSO session at every private management action."""

from dataclasses import dataclass

from fastapi import HTTPException, Request

from . import sso


@dataclass(frozen=True)
class AdminActor:
    account_id: str
    permissions: frozenset[str]


def require(*permissions, any_of=False):
    def dependency(request: Request):
        session = request.headers.get("x-core-admin-session", "")
        expected_actor = request.headers.get("x-core-admin-actor", "")
        if not session or len(session) > 2048 or not expected_actor:
            raise HTTPException(401, "관리자 세션이 필요합니다.")
        identity = sso.call("admin-access", {"session_token": session})
        granted = identity.get("permissions")
        if (identity.get("account_id") != expected_actor or identity.get("can_access_admin") is not True
                or not isinstance(granted, list) or any(not isinstance(value, str) for value in granted)):
            raise HTTPException(403, "관리자 권한을 확인할 수 없습니다.")
        allowed = frozenset(granted)
        authorized = bool(allowed.intersection(permissions)) if any_of else set(permissions) <= allowed
        if not authorized:
            raise HTTPException(403, "이 작업에 필요한 문제집 관리 권한이 없습니다.")
        return AdminActor(expected_actor, allowed)
    return dependency
