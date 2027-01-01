import json
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest
from fastapi import HTTPException

from problems_service import source_registry as registry, sso
from problems_service.config import settings
from tools.migrate_sources import migrate


def test_source_references_and_roles_are_stable_across_renames(monkeypatch):
    with closing(sqlite3.connect(':memory:')) as db:
        db.row_factory = sqlite3.Row
        db.executescript(registry.SCHEMA)
        cup = str(uuid4())
        uid = str(uuid4())
        ref = registry.register(db, '2026 HEPC', contest_id=cup)
        assert registry.register(db, 'Another title', contest_id=cup) == ref
        external = registry.register(db, ' 2026   HEPC ', url='https://example.org/')
        assert external != ref
        assert registry.register(db, '2026 HEPC', url='https://example.org/') == external
        assert registry.register(db, '2026 HEPC', url='https://example.org/2') != external
        info = dict(label=None, sources={}, credits=[{'kind': k, 'name': '@old'} for k in ('author', 'reviewer')])
        doc = {}
        registry.save(db, doc, info, ref, identities={'old': (uid, 'old')})
        assert registry.reference(db, doc)['url'].endswith('/' + cup)
        monkeypatch.setattr(sso, 'public_profiles', lambda ids: {uid: {'handle': 'new'}})
        identities = {}
        current = registry.load(db, doc, identities=identities)
        assert current['credits'] == [{'kind': k, 'name': '@new'} for k in ('author', 'reviewer')]
        assert uid not in json.dumps(current)
        again = {}
        registry.save(db, again, current, ref, identities=identities)
        assert again == doc
        assert db.execute('select count(*) from problem_credits').fetchone()[0] == 2
        assert db.execute('select count(*) from problem_credit_accounts').fetchone()[0] == 1
        monkeypatch.setattr(sso, 'public_profiles', lambda ids: {})
        assert registry.load(db, doc) == current
        current['credits'].append({'kind': 'author', 'name': '@old'})
        with pytest.raises(HTTPException) as exc:
            registry.save(db, {}, current, ref, identities={**identities, 'old': (uid, 'old')})
        assert exc.value.status_code == 422


def test_migration_is_rehearsable_reversible_before_commit_and_repeatable(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    old = tmp_path / 'catalog-sources.json'
    old.write_text(json.dumps({'first': 'Cup', 'second': 'Cup'}))
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('CREATE TABLE publications(id INTEGER PRIMARY KEY,source_kind,source_id,current_revision_id,digest,document)')
        for i, key in enumerate(('first', 'second'), 1):
            note = 'keep\n출처 · license ' + key + ' · 한국어 번역 및 편집 ZOJ'
            raw = {'statement': '<!--ZOJ_META:' + json.dumps({'note': note}) + '-->body', 'algorithm_ids': ['math']}
            db.execute('insert into publications values(?,?,?,?,?,?)', (i, 'editor', key, i, 'digest', json.dumps(raw)))
        db.commit()
        with pytest.raises(ValueError, match='changed'):
            migrate(db, 'stage', expected='incorrect')
        assert not db.execute("select 1 from sqlite_master where name='problem_sources'").fetchone()
        first = migrate(db, 'stage')
        assert first['updated'] == 2
        assert db.execute('select count(*) from problem_sources').fetchone()[0] == 1
        old.unlink()
        assert migrate(db, 'compact', expected=first['projection'])['updated'] == 2
        assert migrate(db, 'compact', expected=first['projection'])['updated'] == 0
        for row in db.execute('select * from publications'):
            doc = json.loads(row['document'])
            assert 'attribution' not in doc and 'license' not in doc['statement']
            assert 'keep' in doc['statement'] and doc['algorithm_ids'] == ['math']
            assert registry.load(db, doc) == {'sources': {'ko': 'license ' + row['source_id']}, 'label': None,
                                               'credits': [{'kind': 'ko_translation_edit', 'name': 'ZOJ'}]}
            assert registry.reference(db, doc)['title'] == 'Cup'


def test_install_updates_documents_only_and_aborts_on_live_edit(tmp_path, monkeypatch):
    from tools.migrate_sources import install
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    baseline, trial, live = [tmp_path / name for name in ("old", "new", "live")]
    with closing(sqlite3.connect(live, uri=True)) as db:
        db.execute('CREATE TABLE publications(id INTEGER PRIMARY KEY,source_kind,source_id,current_revision_id,digest,document)')
        db.execute("INSERT INTO publications VALUES(1,'editor','test',2,'sha','{}')")
        db.commit()
        with closing(sqlite3.connect(baseline)) as original, closing(sqlite3.connect(trial)) as target:
            db.backup(original)
            db.backup(target)
            migrate(target, 'stage')
        db.execute("UPDATE publications SET document='{\"title\":\"new\"}' WHERE id=1")
        db.commit()
        with pytest.raises(ValueError, match="changed"):
            install(db, baseline, trial)
        assert db.execute("SELECT document FROM publications").fetchone()[0] == '{"title":"new"}'
        db.execute("UPDATE publications SET document='{}' WHERE id=1")
        db.commit()
    with closing(sqlite3.connect(live, uri=True)) as db:
        install(db, baseline, trial)
        assert db.execute('SELECT current_revision_id,digest FROM publications').fetchone() == (2, 'sha')
        assert db.execute('SELECT count(*) FROM problem_attributions').fetchone() == (1,)
        assert db.execute("SELECT json_extract(document,'$.attribution_id') FROM publications").fetchone()[0] == 1
