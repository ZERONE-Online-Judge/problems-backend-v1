import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from . import inbox, editor_transfer, community, core_admin, discovery, groups, identity_routes, language_service, management, publication_updates, publications, rejudging, submissions, workbooks, workspace
from .config import settings
from .archive_storage import archive_directory
from . import solved_ac, rankings
from .background import background, verify_database


@asynccontextmanager
async def lifespan(app):
    archive_directory()
    if settings.process_role == "api":
        # A staged HTTP process must not migrate, recover workspaces or claim jobs.
        await asyncio.to_thread(verify_database, settings.schema_signature)
        yield
    else:
        async with background():
            yield


app = FastAPI(title="ZOJ Problems API", lifespan=lifespan,
              docs_url=None if settings.env == "production" else "/docs",
              redoc_url=None if settings.env == "production" else "/redoc",
              openapi_url=None if settings.env == "production" else "/openapi.json")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()],
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    # Raw invalid input may contain unpaired Unicode surrogates. Echoing it
    # makes JSONResponse itself fail to encode a valid 422 error response.
    return JSONResponse({"detail": [
        {key: item[key] for key in ("type", "loc", "msg") if key in item}
        for item in exc.errors()
    ]}, status_code=422)

@app.middleware("http")
async def private_responses(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    if (request.url.path.startswith("/api/community/") or request.url.path == "/api/solved-ac/sso" or request.headers.get("authorization") or request.url.path in {"/api" + editor_transfer.EXPORT, "/api" + publications.EDITOR_PATH, "/api" + publication_updates.EDITOR_PATH}
            or request.url.path.startswith("/api/auth/")):
        response.headers["Cache-Control"] = "private, no-store"
    return response


@app.exception_handler(HTTPException)
async def editor_errors(request: Request, exc: HTTPException):
    if request.url.path not in {"/api" + editor_transfer.EXPORT, "/api" + publications.EDITOR_PATH, "/api" + publication_updates.EDITOR_PATH}:
        return await http_exception_handler(request, exc)
    error = exc.detail if isinstance(exc.detail, dict) else {"code": "publication_error", "message": exc.detail}
    return JSONResponse({"error": error}, status_code=exc.status_code, headers=exc.headers)


for router in (
    solved_ac.router, inbox.router, editor_transfer.router, publications.router, publication_updates.router, publication_updates.admin_router,
    submissions.router, community.router, workbooks.router, workspace.router,
    discovery.router, rankings.router, groups.router, identity_routes.router, core_admin.router, management.router, language_service.router,
):
    app.include_router(router, prefix="/api")


@app.get("/api/health")
def health():
    return {"service": "zoj-problems", "status": "ok", "release": settings.release_sha,
            "process_role": settings.process_role}
