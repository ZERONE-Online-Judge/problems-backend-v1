import json
from pydantic import SecretStr
from problems_service import core_judge, sample_runs
from problems_service.config import settings
from problems_service.db import connect
from test_submission_sharing import sharing, headers, problem


def test_sample_run_is_private_unscored_and_uses_all_public_pairs(sharing, monkeypatch):
    client, _ = sharing
    monkeypatch.setattr(settings, "core_judge_token", SecretStr("a" * 40))
    monkeypatch.setattr(settings, "core_judge_api_url", "https://example.test/api")
    calls = []
    def send(path, method="GET", **kwargs):
        calls.append((path, method, kwargs))
        return {"id": calls[0][2]["payload"]["id"], "status": "judging",
                "testcase_results": [{"index": 1, "output_base64": "aGkK", "final_status": "accepted",
                                      "runtime_ms": 0, "memory_kb": 42, "judge_message": "private"}]}
    monkeypatch.setattr(core_judge, "request", send)
    with connect() as db:
        document = json.loads(db.execute("SELECT document FROM publications WHERE id=1").fetchone()[0])
        document["statement"] = '<!--ZOJ_META:{"examples":[{"output":"hi"},{"input":"3","output":"2"}]}-->'
        db.execute("UPDATE publications SET document=? WHERE id=1", (json.dumps(document),))
        count = db.execute("SELECT COUNT(*) FROM submissions").fetchone()[0]
    url = "/api/problems/1/sample-runs"
    data = {"language": "python311", "source_code": "print('hi')", "testcases": [{"input_text": "not allowed"}]}
    assert client.post(url, json=data).status_code == 401
    response = client.post(url, headers=headers("author"), json=data)
    assert response.status_code == 202, response.text
    path = url + "/" + response.json()["token"]
    job = calls[0][2]["payload"]["assignment"]
    assert job["collect_all_results"] and not job["package_files"]
    assert [case["input_text"] for case in job["testcases"]] == ["", "3"]
    assert client.get(path, headers=headers("reader")).status_code == 404
    assert client.get(path.replace("/1/", "/2/"), headers=headers("author")).status_code == 404
    assert len(calls) == 1
    r = client.get(path, headers=headers("author"))
    assert r.json()["cases"] == [dict(index=1, output="hi\n", status="accepted", runtime_ms=0, memory_kb=42,
                                      truncated=False, error="")]
    assert client.post(url, headers=headers("author"), json=data).status_code == 429
    with connect() as db:
        assert count == db.execute("SELECT COUNT(*) FROM submissions").fetchone()[0]


def test_diagnostics_and_separate_result_files():
    result = sample_runs.progress("id", dict(id="id", status="completed", result_available=True), lambda: {
        "result": {"final_status": "compile_error", "compile_message": "/var/lib/zerone-judge/abc/Main.cc:1"}
    })
    assert result["error"] == "Main.cc:1" and result["done"]
    error = sample_runs.progress("id", dict(id="id", status="failed", error="sensitive"), lambda: None)
    assert error["status"] == "system_error" and not error["error"]


def test_complete_sample_console_preserves_caret_and_first_error():
    diagnostic = "Main.c:3:16: error: expected ';' before 'return'\n    3 |     puts(\"hi\")\n      |               ^\n" + "note\n" * 4000
    result = sample_runs.progress("id", dict(id="id", status="completed", result={
        "final_status": "compile_error", "compile_message": diagnostic
    }), lambda: None)
    assert result["error"] == diagnostic
    result = sample_runs.progress("id", dict(id="id", status="judging", testcase_results=[
        dict(index=1, final_status="runtime_error", judge_message=diagnostic)
    ]), lambda: None)
    assert result["cases"][0]["error"] == diagnostic
