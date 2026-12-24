"""Problems service client for the isolated Core judge dispatcher."""

from collections.abc import Callable
import base64
import ssl
from typing import BinaryIO
from uuid import UUID

import httpx
from fastapi import HTTPException

from .auth import upstream_failure
from .runtime_errors import runtime_reason
from .config import settings


CHUNK = 1024 * 1024
ACTIVE = {"waiting", "preparing", "judging"}
TERMINAL = {"completed", "failed", "cancelled", "canceled"}


def enabled() -> bool:
    return settings.core_judge_api_url is not None


def request(path, method="GET", *, timeout=15, inbound: BinaryIO | None = None, actor_account_id=None, payload=None, refs=False, job_id=None, problem_label=None):
    token = settings.core_judge_token.get_secret_value() if settings.core_judge_token else ""
    if not enabled() or len(token) < 32:
        raise upstream_failure()
    headers = {"Authorization": f"Bearer {token}"}
    if problem_label:
        number, title = problem_label
        headers["X-ZOJ-Problem-Number"] = str(number)
        headers["X-ZOJ-Problem-Title"] = base64.b64encode(title[:255].encode()).decode("ascii")
    if job_id:
        headers["X-ZOJ-Judge-Job-Id"] = job_id
    if actor_account_id:
        try:
            headers["X-ZOJ-Actor-Account-Id"] = str(UUID(actor_account_id))
        except ValueError:
            pass
    options = {}
    if payload is not None:
        options["json"] = payload
    if refs:
        headers["X-ZOJ-Snapshot-Refs"] = "1"
    if inbound is not None:
        headers["Content-Type"] = "application/zip"
        options["content"] = iter(lambda: inbound.read(CHUNK), b"")
    try:
        ca_file = settings.core_judge_ca_file
        verify = ssl.create_default_context(cafile=str(ca_file)) if ca_file else True
        response = httpx.request(
            method, str(settings.core_judge_api_url).rstrip("/") + "/judge/v1/problems" + path,
            headers=headers, timeout=httpx.Timeout(timeout, connect=min(5, timeout)),
            trust_env=False, follow_redirects=False, verify=verify, **options,
        )
    except (httpx.HTTPError, OSError):
        raise upstream_failure() from None
    if 400 <= response.status_code < 500 and response.status_code not in (401, 403, 408, 429):
        try:
            payload = response.json()
            error = payload.get("error") or payload.get("detail") or {}
        except (ValueError, AttributeError):
            error = {}
        if not isinstance(error, dict):
            error = {}
        raise HTTPException(response.status_code, detail={
            "code": error.get("code", "invalid_request"),
            "message": error.get("message", "공용 채점 요청을 처리하지 못했습니다."),
        })
    if not response.is_success:
        raise upstream_failure()
    try:
        payload = response.json()
        data = payload.get("data", payload)
    except (ValueError, AttributeError):
        raise upstream_failure() from None
    if not isinstance(data, dict):
        raise upstream_failure()
    return data


def validate_package(package: BinaryIO):
    value = request("/package/validate", "POST", timeout=300, inbound=package)
    if not isinstance(value.get("document"), dict) or not isinstance(value.get("judge"), dict):
        raise upstream_failure()
    from .catalog_migration import normalize_spec
    return normalize_spec(value)


def normalize_run(run: dict, submission_id: str, fetch_result: Callable[[], dict]):
    status = run.get("status")
    if run.get("id") != submission_id or status not in ACTIVE | TERMINAL:
        raise upstream_failure()
    result = run.get("result")
    if status in TERMINAL and result is None and run.get("result_available"):
        result = fetch_result().get("result")
    result = result if isinstance(result, dict) else {}
    if status in TERMINAL:
        status = result.get("final_status", "system_error") if status == "completed" else "system_error"

    cases = result.get("testcase_results") or run.get("testcase_results") or ()
    message = result.get("compile_message") or result.get("judge_message")
    return {
        "id": submission_id,
        "status": status,
        "progress_current": run["progress_current"],
        "progress_total": run["progress_total"],
        "runtime_ms": result.get("runtime_ms"),
        "memory_kb": result.get("memory_kb"),
        "message": message[:2048] if isinstance(message, str) and status == "compile_error" else None,
        "runtime_reason": runtime_reason(result.get("judge_message")) if status == "runtime_error" else None,
        "summary_only": result.get("testcase_results") is None,
        "failed_testcase_order": result.get("failed_testcase_order"),
        "testcase_results": [{"index": case["index"], "status": case["final_status"]} for case in cases],
    }


def get_run(submission_id: str):
    path = f"/jobs/{submission_id}"
    return normalize_run(request(path), submission_id, lambda: request(path + "/result"))


def cached_hashes(hashes, *, job_id=None):
    # Unsupported or temporarily unavailable lookups keep the original full ZIP path.
    if not hashes or len(hashes) > 2102:
        return set()
    try:
        reply = request("/artifacts/lookup", "POST", timeout=5, payload={"hashes": sorted(hashes)}, job_id=job_id)
    except HTTPException as exc:
        if exc.status_code in (401, 403, 429):
            raise
        return set()
    present = reply.get("present")
    if (reply.get("snapshot_refs") is not True or not isinstance(present, list)
            or not all(isinstance(h, str) and h in hashes for h in present)):
        return set()
    return set(present)


def submit_snapshot(submission_id: str, snapshot: BinaryIO, *, actor_account_id=None, refs=False, problem_label=None):
    run = request(f"/snapshots/{submission_id}", "POST", timeout=120, inbound=snapshot,
                  actor_account_id=actor_account_id, refs=refs, problem_label=problem_label)
    return normalize_run(run, submission_id, lambda: request(f"/jobs/{submission_id}/result"))
