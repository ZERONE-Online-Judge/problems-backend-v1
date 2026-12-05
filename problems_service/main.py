import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from . import community, core_admin, discovery, groups, identity_routes, management, publication_updates, publications, rejudging, submissions, workbooks
from .config import settings
from .db import init_db


@asynccontextmanager
async def lifespan(app):
    await asyncio.to_thread(init_db)
    from .temporary_workspaces import recover
    await asyncio.to_thread(recover)
    stop = asyncio.Event()
    worker = asyncio.create_task(submissions.dispatch(stop))
    proposal_worker = asyncio.create_task(management.dispatch(stop))
    rejudge_worker = asyncio.create_task(rejudging.dispatch(stop))
    try:
        yield
    finally:
        stop.set()
        await worker
        await proposal_worker
        await rejudge_worker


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
    if (request.headers.get("authorization") or request.url.path in {"/api" + publications.EDITOR_PATH, "/api" + publication_updates.EDITOR_PATH}
            or request.url.path.startswith("/api/auth/")):
        response.headers["Cache-Control"] = "private, no-store"
    return response


@app.exception_handler(HTTPException)
async def editor_errors(request: Request, exc: HTTPException):
    if request.url.path not in {"/api" + publications.EDITOR_PATH, "/api" + publication_updates.EDITOR_PATH}:
        return await http_exception_handler(request, exc)
    error = exc.detail if isinstance(exc.detail, dict) else {"code": "publication_error", "message": exc.detail}
    return JSONResponse({"error": error}, status_code=exc.status_code, headers=exc.headers)


for router in (
    publications.router, publication_updates.router, publication_updates.admin_router,
    submissions.router, community.router, workbooks.router,
    discovery.router, groups.router, identity_routes.router, core_admin.router, management.router,
):
    app.include_router(router, prefix="/api")


@app.get("/api/health")
def health():
    return {"service": "zoj-problems", "status": "ok", "release": settings.release_sha}
