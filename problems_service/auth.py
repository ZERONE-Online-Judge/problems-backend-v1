from typing import Annotated

import httpx
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ValidationError

from . import sso
from .config import settings


class ProblemsUser(BaseModel):
    account_id: str
    handle: str | None = None
    is_service_master: bool = False
    display_name: str | None = None
    avatar_url: str | None = None
    avatar_emoji: str | None = None
    permissions: list[str] = []
    can_access_admin: bool = False

    @property
    def can_manage_community(self) -> bool:
        return self.is_service_master or (self.can_access_admin and "problems.community.manage" in self.permissions)


bearer = HTTPBearer(auto_error=False)
Credential = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def upstream_failure():
    return HTTPException(503, detail={"code": "upstream_unavailable", "message": "ZOJ 연동에 실패했습니다. 잠시 후 다시 시도하세요."})


def fetch_identity(credential: Credential):
    if credential is None:
        raise HTTPException(401, detail="ZOJ에 로그인해 주세요.")
    if sso.enabled():
        identity = sso.call("access-token/introspect", {"access_token": credential.credentials})
        try:
            return ProblemsUser.model_validate(identity)
        except ValidationError:
            raise upstream_failure()
    url = str(settings.identity_api).rstrip("/") + "/auth/general/problems-session"
    try:
        response = httpx.get(url, headers={"Authorization": "Bearer " + credential.credentials}, timeout=5, trust_env=False, follow_redirects=False)
        if response.status_code in (401, 403):
            raise HTTPException(401, detail="ZOJ 세션이 만료되었습니다. 다시 로그인해 주세요.")
        response.raise_for_status()
        value = response.json()
        if not isinstance(value, dict):
            raise upstream_failure()
        return ProblemsUser.model_validate(value.get("data", value))
    except (httpx.HTTPError, ValueError, ValidationError):
        raise upstream_failure()


def optional_problems_user(credential: Credential):
    if credential is not None:
        return fetch_identity(credential)
    return None


def require_problems_user(account: Annotated[ProblemsUser, Depends(fetch_identity)]):
    if account.handle is None:
        raise HTTPException(409, detail={"code": "problems_handle_required", "message": "ZOJ Problems 아이디를 먼저 등록해 주세요."})
    return account


def require_reviewer(account: Annotated[ProblemsUser, Depends(require_problems_user)]):
    if not account.is_service_master:
        raise HTTPException(403, detail="문제 승인 권한이 필요합니다.")
    return account
