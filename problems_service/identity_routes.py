"""Browser entry points for the independent Problems service's SSO session."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .user_rating import account_badges
from . import solved_provider, sso
from .auth import ProblemsUser, fetch_identity
from .config import settings


router = APIRouter(prefix="/auth/general", tags=["problems identity"])
Viewer = Annotated[ProblemsUser, Depends(fetch_identity)]


class HandleUpdate(BaseModel):
    handle: str = Field(pattern=r"^[a-z0-9_.]{4,16}$")


def cookie(request):
    return request.cookies.get(sso.COOKIE, "")


def browser_request(request):
    if not sso.enabled():
        raise HTTPException(503, detail="ZOJ SSO 연결이 설정되지 않았습니다.")
    if request.headers.get("origin") != settings.site_origin.rstrip("/"):
        raise HTTPException(403, detail="허용되지 않은 로그인 요청입니다.")


@router.post("/problems-sso")
def restore(request: Request, response: Response):
    browser_request(request)
    session_token = cookie(request)
    if not session_token:
        raise HTTPException(401, detail="ZOJ SSO로 로그인해 주세요.")
    session = sso.call("session", {"session_token": session_token, "issue_access_token": True})
    response.headers["Cache-Control"] = "private, no-store"
    return {"data": {
        "access_token": session["access_token"],
        "account": {key: session[key] for key in ("account_id", "email", "display_name")},
    }}


@router.post("/problems-logout")
def logout(request: Request, response: Response):
    browser_request(request)
    session_token = cookie(request)
    result = sso.call("logout", {"session_token": session_token}) if session_token else {"revoked": False}
    response.delete_cookie(
        sso.COOKIE, path="/", domain=settings.sso_cookie_domain,
        secure=settings.sso_cookie_secure, httponly=True, samesite="lax",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return {"data": result}


@router.get("/problems-id")
def current_profile(viewer: Viewer):
    return {"data": {**({"solved_available": True} if solved_provider.enabled() else {}),
                     "handle": viewer.handle, "is_service_master": viewer.is_service_master,
                     "avatar_url": viewer.avatar_url, "avatar_emoji": viewer.avatar_emoji,
                     **(account_badges([viewer.account_id]).get(viewer.account_id, {}) if viewer.handle else {"user_tier": None}),
                     "can_manage_community": viewer.can_manage_community,
                     "service_admin": viewer.can_access_admin or viewer.is_service_master}}


@router.put("/problems-id")
def register(body: HandleUpdate, request: Request, viewer: Viewer):
    browser_request(request)
    session_token = cookie(request)
    session = sso.call("session", {"session_token": session_token})
    if session["account_id"] != viewer.account_id:
        raise HTTPException(401, detail="계정이 변경되었습니다. 다시 로그인해 주세요.")
    changed = sso.call("profile", {"session_token": session_token, "handle": body.handle})
    return {"data": {"handle": changed["handle"], "is_service_master": changed["is_service_master"],
                     "avatar_url": changed.get("avatar_url"), "avatar_emoji": changed.get("avatar_emoji"),
                     **account_badges([viewer.account_id]).get(viewer.account_id, {}),
                     "can_manage_community": viewer.can_manage_community,
                     "service_admin": changed.get("can_access_admin", viewer.can_access_admin) or changed["is_service_master"]}}
