import json

from fastapi.testclient import TestClient

from problems_service.config import settings
from problems_service.db import connect, init_db
from problems_service.main import app
from problems_service.publications import parse_statement


def test_example_placeholder_is_not_an_explanation():
    notes = ["공식 예제", "예제", "Official sample 1", "공식 예제와 달리 2를 더한다.", "예제에서 $a=3$이다."]
    examples = [{"input": "", "output": "공식 예제", "note": t} for t in notes]
    raw = "<!--ZOJ_META:" + json.dumps({"examples": examples}) + "-->\n본문"
    items = parse_statement(raw, lambda s: s)["examples"]
    assert [i["note"] for i in items] == ["", "", "", *notes[3:]]
    assert all(i["input"] == "" and i["output"] == "공식 예제" for i in items)


def test_public_algorithm_filters_and_spoilers(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "core_judge_api_url", None)
    init_db()
    doc = json.dumps({"title": "문제", "time_limit_ms": 1000, "memory_limit_mb": 128})
    with connect() as db:
        db.executemany("""
            INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,
                                     title,document,judge_spec,status,requested_at,reviewed_at)
            VALUES (?, ?, ?, 1, ?, 'a', 'author', ?, ?, '{}', ?, '2026-01-01', ?)
        """, [(i, kind, key, str(i), f"문제 {i}", doc, state, None if state == "pending" else "2026-01-02")
              for i, kind, key, state in [(1, "editor", "one", "approved"), (2, "contest", "two", "approved"),
                                          (3, "editor", "three", "pending"), (4, "editor", "two", "approved")]])
    client = TestClient(app)
    path = tmp_path / "catalog-algorithms.json"
    assert client.get("/api/problems/1").json()["algorithms"] == []
    path.write_text(json.dumps({"editor:one": ["strings", "dp", "dp", "bad"],
                                "contest:two": ["dp"], "editor:three": ["dp", "strings"]}))
    assert {"id": "dp", "label": "다이나믹 프로그래밍"} in client.get("/api/problem-algorithms").json()
    assert [t["id"] for t in client.get("/api/problems/1").json()["algorithms"]] == ["strings", "dp"]
    base = "/api/problems?algorithm=dp,strings"
    exact = client.get(base).json()
    assert exact["total"] == 1 and exact["items"][0]["id"] == "1"
    assert "algorithms" not in exact["items"][0]
    partial = client.get(base + "&algorithm_match=any&limit=1&offset=1").json()
    assert partial["total"] == 2 and partial["items"][0]["id"] == "2"
    assert client.get(base + "&q=2").json()["total"] == 0
    assert client.get(base + "&state=solved").status_code == 401
    assert client.get("/api/problems?algorithm=not_a_tag").status_code == 422
    assert client.get("/api/problems/random?algorithm=dp,strings").json()["id"] == "1"
    path.write_text('{"editor:one":["geometry"]}')
    assert client.get(base).json()["total"] == 0


def test_catalog_aliases_are_unambiguous_and_resolve_to_a_stable_id():
    from problems_service.catalog_algorithms import canonical_ids
    options = TestClient(app).get("/api/problem-algorithms?details=true").json()
    assert len(options) >= 400
    for choice in options:
        for name in [choice["label"], choice["id"], *choice["aliases"]]:
            assert canonical_ids([name]) == [choice["id"]]
    assert canonical_ids(["ＤＰ", "동적 계획법", "동적계획법", "Dynamic-Programming"]) == ["dp"]
    assert canonical_ids(["", {"invalid": 1}, None, "알 수 없는 분류"]) == []
