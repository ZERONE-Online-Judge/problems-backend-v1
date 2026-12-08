"""A resource-authorized ticket issuer; never receives source or proxies LSP."""
import json
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from zoj_lsp_auth import (SessionRequestError, issue_ticket, normalized_origin,
                          read_session_request, session_response, supports_analysis_profile)

from .auth import ProblemsUser, require_problems_user
from .config import settings
from .judge_catalog import ACTIVE_LANGUAGES, CATALOG_DIGEST, source_filename
from .publications import Db, ProblemId, can_judge, find_problem, programming_languages

router = APIRouter(tags=["language-service"])


def _mint(problem_id, body, db, viewer):
    problem = find_problem(db, problem_id)
    document = json.loads(problem["document"])
    languages = programming_languages(document)
    if not can_judge(problem, json.loads(problem["judge_spec"]), languages):
        raise HTTPException(403, detail={"code": "language_service_read_only", "message": "읽기 전용 문제에서는 분석 연결을 열 수 없습니다."})
    profile = body["profileId"]
    if profile not in ACTIVE_LANGUAGES or profile not in languages or not supports_analysis_profile(profile):
        raise HTTPException(422, detail={"code": "language_service_profile_unsupported", "message": "이 문제에서 사용할 수 있는 분석 언어를 선택해 주세요."})
    session_id = body.get("sessionId") or uuid4().hex
    ticket = issue_ticket(issuer="problems", secret=settings.lsp_signing_key.get_secret_value(),
        subject=viewer.account_id, context=f"problems:problem:{problem_id}", profile_id=profile,
        session_id=session_id, origin=normalized_origin(settings.site_origin), catalog_digest=CATALOG_DIGEST)
    return session_response(ticket=ticket, session_id=session_id, web_socket_url=settings.lsp_ws_url,
        profile_id=profile, source_name=source_filename(profile))


@router.post("/problems/{problem_id}/language-service/session")
async def session(problem_id: ProblemId, request: Request, response: Response, db: Db,
                  viewer: Annotated[ProblemsUser, Depends(require_problems_user)]):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization, Origin"
    if not settings.lsp_enabled:
        raise HTTPException(503, detail={"code": "language_service_disabled", "message": "코드 분석 연결이 아직 설정되지 않았습니다."})
    if request.headers.get("origin") != normalized_origin(settings.site_origin):
        raise HTTPException(403, detail={"code": "language_service_origin_denied", "message": "허용되지 않은 연결 요청입니다."})
    try:
        body = await read_session_request(request.stream(), request.headers.get("content-type", ""))
    except SessionRequestError as error:
        raise HTTPException(error.status_code, detail={"code": "language_service_request_invalid", "message": "분석 연결 입력을 확인해 주세요."}) from None
    return await run_in_threadpool(_mint, problem_id, body, db, viewer)
