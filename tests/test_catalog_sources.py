import json

from problems_service.catalog_sources import source_label
from problems_service.config import settings
from tools.catalog_sources import build, label


def test_event_names_use_provenance_not_account_names(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    contest = dict(source_kind="contest", source_id="p1", author_name="admin")
    editor = dict(contest, source_kind="editor")
    document = {"contest_import": {"contest_title": " 2026 HEPC ", "problem_number": "B"}}
    assert source_label(contest, document) == "2026 HEPC"
    assert source_label(contest, {}) is None
    assert source_label(editor, document) is None
    path = tmp_path / "catalog-sources.json"
    path.write_text(json.dumps({"p1": "2017 UKIEPC", "p2": {"problem": "no"}}))
    assert source_label(editor, {}) == "2017 UKIEPC"
    assert source_label(dict(editor, source_id="p2"), {}) is None
    assert source_label(dict(editor, source_id="p3"), {}) is None
    assert source_label(contest, {}) is None


def test_project_sources_keep_only_verified_event_links(tmp_path):
    records = tmp_path / "inventory.jsonl"
    tasks = tmp_path / "tasks.jsonl"
    author = {"url": "https://open.kattis.com/problem-authors/a", "label": "Test Person"}
    contest = {"url": "https://open.kattis.com/problem-sources/c", "label": "Example Programming Contest (EPC) 2018"}
    records.write_text("\n".join(json.dumps({"id": key, "source": "kattis", "origin_links": links})
                                 for key, links in [("kattis-a", [author]), ("kattis-b", [author, contest])]))
    tasks.write_text("\n".join(json.dumps({"problem_id": ch * 32, "id": f"kattis-{ch}"}) for ch in "ab"))
    assert build(records, tasks) == {"b" * 32: "2018 EPC"}
    assert label("ucpc-2020-a", {"year": "2020"}) == "2020 UCPC"
    assert label("suapc-2026s-normalized-a", {}) == "2026 SUAPC"
    assert label("google-x", {"family": "kickstart", "year": "2019"}) == "2019 Google Kick Start"
    assert label("unlisted", {}) is None


def test_notes_keep_explanations_links_and_literal_mentions():
    from problems_service.attribution import contributors, split_note
    link = '<a href="https://example.org">원문</a>'
    assert split_note(f'<p>해설</p>\r\n<p>출처 · {link}</p>') == ("<p>해설</p>", link)
    assert split_note("출처: [대회](https://contest.zoj.kr/)") == ("", "[대회](https://contest.zoj.kr/)")
    for note in ("원문에서 출처를 확인한다.", "Source code · foo", "Source: x\nExample", "~~~\nSource: x\n~~~"):
        assert split_note(note) == (note, "")
    assert contributors({"credits": [{"kind": "data", "name": "@foo"}]},
                        [{"kind": "data", "handle": "Foo"}]) == [{"kind": "data", "handle": "foo"}]
    assert contributors({"credits": [{"kind": "author", "name": "@foo"}, {"kind": "author", "name": "@FOO"}]},
                        [{"kind": "data", "handle": "Foo"}, {"kind": "data", "handle": "foo"}]) == [
                            {"kind": "author", "handle": "foo"}, {"kind": "data", "handle": "Foo"}]
