import json

import pytest
from fastapi.testclient import TestClient

from problems_service import source_browse, source_catalog, source_registry
from problems_service.config import settings
from problems_service.db import connect, init_db
from problems_service.main import app


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "core_judge_api_url", None)
    init_db()
    with connect() as db:
        for i, name in enumerate(["2026 HEPC", "HEPC 2025", "Hidden", None, "2026 HEPC"], 1):
            ref = source_registry.register(db, name, contest_id="11223344-5566-7788-9900-001122334455"
                                           if i in (1, 5) else None) if name else None
            document = {"time_limit_ms": 1000, "memory_limit_mb": 128}
            source_registry.save(db, document, dict(label=None, sources={"ko": "Original license"}, credits=[]), ref)
            db.execute("""INSERT INTO publications(id,source_kind,source_id,source_revision,digest,
                author_id,author_name,title,document,judge_spec,status,requested_at)
                VALUES (?, 'editor', ?, 1, 'abc', 'a', 'writer', ?, ?, '{}', ?, 'today')""",
                       (i, str(i), "% title" if i == 4 else "문제", json.dumps(document),
                        "pending" if i == 3 else "approved"))
        source_catalog.add_entry(db, 1, ref, stage="Final", division="Open", code="A",
                                 division_id="private", reference_url="https://private.example")
        source_catalog.add_entry(db, 1, ref, stage="Qualifier", division="COSS", code="B")
        source_catalog.add_entry(db, 5, ref, stage="Final", division="MOSS", code="C")
    return TestClient(app)


def test_public_directory_and_paths(client):
    answer = client.get("/api/problem-sources")
    assert answer.status_code == 200 and "no-store" in answer.headers["cache-control"]
    data = answer.json()
    assert data["total"] == 3 and len(data["items"]) == 1
    group = data["items"][0]
    assert group["name"] == "HEPC" and group["count"] == 3 and group["hosted"] and group["solved"] is None
    assert [e["year"] for e in group["editions"]] == [2026, 2025]
    with connect() as db:
        assert source_browse.overview(db, {1, 3, 4})["items"][0]["solved"] == 1
    card = client.get("/api/problems?series=1&limit=1").json()["items"][0]
    detail = client.get("/api/problems/1").json()
    assert card["source_path"] == detail["source_path"]
    assert [s["code"] for s in card["source_path"]["sections"]] == ["A", "B"]
    assert detail["source"] == "Original license"
    assert not any(key in answer.text + json.dumps(card) for key in ["private", "11223344", "Hidden"])


def test_source_search_and_filters(client):
    def ids(**params):
        data = client.get("/api/problems", params=params).json()
        return [item["id"] for item in data["items"]]

    assert ids(q="HEPC 2026") == ids(q="2026 hepc") == ["1", "5"]
    assert ids(q="ERICA COSS") == ["1"]
    assert ids(q="1") == ["1"]
    assert ids(q="%") == ids(q="title") == ["4"]
    assert ids(q="Hidden") == ids(q="_") == []
    assert ids(series=1, year=2026, stage="Final", division="COSS") == []
    assert ids(series=1, year=2026, q="문제", offset=1) == ["5"]
    assert ids(series=1, year=2025, q="COSS") == ids(series=999) == []
    assert client.get("/api/problems/random?series=1&division=Open").json()["id"] == "1"
    assert client.get("/api/problems/random?series=1&year=2025&division=Open").status_code == 404
    assert client.get("/api/problems?series=1&year=bad").status_code == 422
    with connect() as db:
        db.execute("UPDATE publications SET status='rejected' WHERE id=1")
    assert ids(q="COSS") == []
    assert client.get("/api/problem-sources").json()["total"] == 2


@pytest.mark.parametrize("license_link", [
    "[CC-BY-3.0](https://creativecommons.org/licenses/by/3.0/)",
    "[Public-Domain-Mark-1.0](https://creativecommons.org/about/pdm)",
])
def test_edition_alias_in_archive_citation(client, license_link):
    title = "[Ada Loveslaces](https://open.kattis.com/problems/adaloveslaces)"
    edition = "2020-2021 North Central North America and Southern California ICPC Regional Contest"
    original = f"{title} · Marc Furon · {edition} · {license_link}"
    with connect() as db:
        short = source_registry.register(db, "2020-2021 ICPC NCNA / SoCal")
        full = source_registry.register(db, edition)
        series = db.execute("SELECT series_id FROM source_editions WHERE source_id=?", (short,)).fetchone()[0]
        db.execute("UPDATE source_editions SET series_id=? WHERE source_id=?", (series, full))
        detail = dict(source_path=dict(series_id=series, year=2020, end_year=2021),
                      source=original, statement_translations={"en": {"source": original}})
        source_browse.omit_repeated_edition(db, detail)
        expected = f"{title} · Marc Furon · {license_link}"
        assert detail["source"] == detail["statement_translations"]["en"]["source"] == expected
        for value in (edition, f"{title} · {edition}\n{license_link}", f"{title} · {edition} · Author"):
            detail["source"] = value
            source_browse.omit_repeated_edition(db, detail)
            assert detail["source"] == value
        detail["source"] = original
        detail["source_path"]["end_year"] = None
        source_browse.omit_repeated_edition(db, detail)
        assert detail["source"] == original
