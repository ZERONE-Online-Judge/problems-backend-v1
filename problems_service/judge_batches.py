from .submission_catalog import require_current as require_current_catalog, wire as assignment_profile
"""Editor-compatible bounded snapshots and ordered result reduction.

The package is immutable. A persisted batch contains original testcase indexes;
it can therefore be rebuilt after a restart without loading large files in RAM.
"""

import hashlib
import json
import shutil
import zipfile
from .package_reader import open_package
from .runtime_errors import public_runtime_reason

from .publications import SOURCE_NAMES, archive_path


MAX_FILE_BYTES = 128 * 1024**2
MAX_SOURCE_BYTES = 1024**2
MAX_MANIFEST_BYTES = 2 * 1024**2
MAX_ARCHIVE_BYTES = 512 * 1024**2
MAX_CONTENT_BYTES = 508 * 1024**2
FINAL = {
    "accepted", "wrong_answer", "compile_error", "runtime_error", "time_limit_exceeded",
    "memory_limit_exceeded", "output_limit_exceeded", "system_error",
}
ACTIVE = {"waiting", "preparing", "judging"}


def data_paths(spec):
    paths = {case["input_sha"]: case["input"] for case in spec["testcases"]}
    paths.update({case["answer_sha"]: case["output"] for case in spec["testcases"]})
    paths.update({item["sha256"]: item["path"] for item in spec["resources"]})
    return paths


def plan(job, spec):
    code = job["source_code"].encode()
    if len(code) > MAX_SOURCE_BYTES:
        raise ValueError("Source code exceeds 1 MiB")
    code_sha = hashlib.sha256(code).hexdigest()
    paths = data_paths(spec)
    with open_package(archive_path(job["digest"])) as package:
        sizes = {sha: package.getinfo(path).file_size for sha, path in paths.items()}
    if any(size > MAX_FILE_BYTES for size in sizes.values()):
        raise ValueError("A judge data file exceeds 128 MiB")
    sizes[code_sha] = len(code)
    base = {code_sha, *(resource["sha256"] for resource in spec["resources"])}
    base_size = sum(sizes[sha] for sha in base)
    known, size, batch, batches = set(base), base_size, [], []
    seen = set()
    for case in spec["testcases"]:
        index = case["index"]
        if not isinstance(index, int) or isinstance(index, bool) or index < 1 or index in seen:
            raise ValueError("Invalid testcase identity")
        seen.add(index)
        hashes = {case["input_sha"], case["answer_sha"]}
        extra = sum(sizes[sha] for sha in hashes - known)
        if batch and size + extra > MAX_CONTENT_BYTES:
            batches.append(batch)
            known, size, batch = set(base), base_size, []
            extra = sum(sizes[sha] for sha in hashes - known)
        if size + extra > MAX_CONTENT_BYTES:
            raise ValueError("A testcase and shared resources exceed the 508 MiB judge batch limit")
        known.update(hashes)
        size += extra
        batch.append(index)
    if batch:
        batches.append(batch)
    if not batches:
        raise ValueError("No testcases to judge")
    return [{
        "batch_index": index,
        # Keep the old single-job operation identity for compatible retries.
        "operation_id": (job.get("execution_id") or job["id"]) if len(batches) == 1 else hashlib.sha256(
            json.dumps(["problems-batch-v1", job.get("execution_id") or job["id"], job["digest"], orders], separators=(",", ":")).encode()
        ).hexdigest()[:32],
        "case_orders": orders,
    } for index, orders in enumerate(batches)]


def batch_hashes(spec, orders):
    selected = set(orders)
    return set(data_paths({**spec, "testcases": [c for c in spec["testcases"] if c["index"] in selected]}))


def write_snapshot(target, job, spec, *, operation_id=None, case_orders=None, cached=()):
    require_current_catalog(job)
    document = json.loads(job["document"])
    code = job["source_code"].encode()
    if len(code) > MAX_SOURCE_BYTES:
        raise ValueError("Source code exceeds 1 MiB")
    code_sha = hashlib.sha256(code).hexdigest()
    selected = set(case_orders) if case_orders is not None else {case["index"] for case in spec["testcases"]}
    cases = [case for case in spec["testcases"] if case["index"] in selected]
    if len(cases) != len(selected) or not cases:
        raise ValueError("Invalid persisted batch")
    subset = {**spec, "testcases": cases}
    paths = data_paths(subset)
    manifest = {
        "format": "zoj-editor-judge-v1", **assignment_profile(job["language"]), "operation_id": operation_id or job.get("execution_id") or job["id"],
        "project_id": hashlib.sha256(("problems:" + str(job["problem_id"])).encode()).hexdigest()[:32],
        "context_hash": job["digest"],
        "source": {"name": SOURCE_NAMES[job["language"]], "language": job["language"], "sha256": code_sha},
        "time_limit_ms": document["time_limit_ms"], "memory_limit_mb": document["memory_limit_mb"],
        "language_resource_limits": spec["language_resource_limits"],
        "scoring_mode": "ioi" if spec["subtasks"] else "icpc",
        # The agent needs the whole suite only to score independent subtasks.
        "collect_all_results": bool(spec["subtasks"]),
        "testcases": [{key: value for key, value in case.items() if key not in ("input", "output")} for case in cases],
        "resources": [{key: value for key, value in item.items() if key != "path"} for item in spec["resources"]],
    }
    raw_manifest = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    if len(raw_manifest) > MAX_MANIFEST_BYTES:
        raise ValueError("Judge manifest exceeds 2 MiB")
    with open_package(archive_path(job["digest"])) as package:
        sizes = {sha: package.getinfo(path).file_size for sha, path in paths.items() if sha != code_sha}
        if any(size > MAX_FILE_BYTES for size in sizes.values()) or sum(sizes.values()) + len(code) > MAX_CONTENT_BYTES:
            raise ValueError("Judge batch exceeds the Editor data limits")
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as snapshot:
            def entry(name):
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                return info

            snapshot.writestr(entry("manifest.json"), raw_manifest)
            snapshot.writestr(entry(f"blobs/{code_sha}"), code)
            for sha, path in sorted(paths.items()):
                if sha != code_sha and sha not in cached:
                    with package.open(path) as source, snapshot.open(entry(f"blobs/{sha}"), "w", force_zip64=True) as destination:
                        shutil.copyfileobj(source, destination, length=1024**2)
    if target.tell() > MAX_ARCHIVE_BYTES:
        raise ValueError("Judge snapshot exceeds 512 MiB")
    target.seek(0)


def normalize(run, orders, *, scored=True):
    """Fail closed on incomplete/contradictory final evidence, never on progress."""
    value = dict(run)
    status = value.get("status")
    if status == "uploading":
        status = "waiting"
    if status not in ACTIVE | FINAL:
        status = "system_error"
    value["status"] = status
    progress = value.get("progress_current")
    if progress is not None and (not isinstance(progress, int) or isinstance(progress, bool) or progress < 0):
        raise ValueError("Invalid batch progress")
    value["progress_current"] = min(len(orders), progress or 0)
    value["progress_total"] = len(orders)
    if status in FINAL and status not in {"compile_error", "system_error"}:
        evidence = value.get("testcase_results") or []
        failed = value.get("failed_testcase_order")
        if not scored and not evidence and run.get("summary_only"):
            # Ordinary agent runs report a verdict and the original display
            # order of the first failure. Live progress may lag that result.
            if status == "accepted" and failed is None and progress == len(orders):
                return value
            if status != "accepted" and type(failed) is int and failed in orders:
                value["progress_current"] = sorted(orders).index(failed) + 1
                return value
            value["status"] = "system_error"
            return value

        # A worker upgraded mid-judgment can still receive a full receipt.
        # A partial list must never be treated as a summary-only result.
        outcomes = {case["index"]: case["status"] for case in evidence}
        first = next((i for i in sorted(orders) if outcomes.get(i) != "accepted"), None)
        if (len(outcomes) != len(evidence) or set(outcomes) != set(orders)
                or any(outcome not in FINAL - {"compile_error", "system_error"} for outcome in outcomes.values())
                or status != (outcomes.get(first) if first is not None else "accepted")
                or (failed is not None and failed != first)):
            value["status"] = "system_error"
        else:
            value["progress_current"] = len(orders)
    return value


def aggregate(spec, batches):
    runs = [json.loads(batch["result"]) if batch["result"] else {} for batch in batches]
    terminal = all(batch["status"] in FINAL or batch["status"] == "skipped" for batch in batches)
    progress = sum(run.get("progress_current") or 0 for run in runs)
    result = {
        "progress_current": min(len(spec["testcases"]), progress), "progress_total": len(spec["testcases"]),
        "runtime_ms": max((run["runtime_ms"] for run in runs if run.get("runtime_ms") is not None), default=None),
        "memory_kb": max((run["memory_kb"] for run in runs if run.get("memory_kb") is not None), default=None),
        "score": None, "message": None,
    }
    if not terminal:
        active = next((batch for batch in batches if batch["status"] not in FINAL), None)
        result["status"] = active["status"] if active and active["status"] in ACTIVE else "waiting"
        return result
    statuses = [batch["status"] for batch in batches]
    if "system_error" in statuses:
        result["status"] = "system_error"
        return result
    if "compile_error" in statuses:
        result.update(status="compile_error", score=0 if spec["subtasks"] else None,
                      message=next((run.get("message") for run in runs if run.get("message")), None))
        return result
    if not spec["subtasks"]:
        # Batches are dispatched serially. Only an accepted batch may
        # advance to the next one. Never synthesize unexecuted case results.
        verdict = next((s for s in statuses if s != "accepted"), "accepted")
        result["status"] = verdict if verdict in FINAL else "system_error"
        if verdict == "runtime_error":
            result["message"] = public_runtime_reason(runs[statuses.index(verdict)].get("runtime_reason"))
        return result
    outcomes = {case["index"]: case["status"] for run in runs for case in run.get("testcase_results", [])}
    if set(outcomes) != {case["index"] for case in spec["testcases"]}:
        result["status"] = "system_error"
        return result
    failed = next((case["index"] for case in spec["testcases"] if outcomes[case["index"]] != "accepted"), None)
    result["status"] = outcomes[failed] if failed is not None else "accepted"
    if result["status"] == "runtime_error":
        # Never borrow a diagnostic from another batch or failed testcase.
        cause = next((run.get("runtime_reason") for run in runs if run.get("failed_testcase_order") == failed), None)
        result["message"] = public_runtime_reason(cause)
    result["score"] = sum(group["points"] for group in spec["subtasks"]
                          if all(outcomes[index] == "accepted" for index in group["testcase_orders"]))
    return result
