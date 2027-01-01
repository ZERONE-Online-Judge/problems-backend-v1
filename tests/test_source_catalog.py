import json
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest

from problems_service import source_catalog as catalog, source_registry as registry
from tools.index_sources import export, install
from tools.source_catalog_plan import make_plan


@pytest.fixture
def db():
    with closing(sqlite3.connect(':memory:')) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""PRAGMA foreign_keys=ON;
            CREATE TABLE publications(id INTEGER PRIMARY KEY, source_id, title, document, status);
        """ + registry.SCHEMA)
        yield db


def publish(db, pid, ref, title, source='', extra=None):
    doc = extra or {}
    registry.save(db, doc, dict(label=None, sources={'ko': source}, credits=[]), ref)
    db.execute("INSERT INTO publications VALUES(?,?,?,?,'approved')",
               (pid, f'p{pid}', title, json.dumps(doc)))
    db.commit()
    return doc


@pytest.mark.parametrize('title,name,year,end', [
    ('2026 HEPC', 'HEPC', 2026, None), ('HEPC 2025', 'HEPC', 2025, None),
    ('2025-2026 NCNA', 'NCNA', 2025, 2026), ('2020 Cup (March 6 2021)', 'Cup', 2020, None),
    ('2026년 대학 대회', '대학 대회', 2026, None), ('Cup (2025)', 'Cup', 2025, None),
    ('Cup 2021/2025', 'Cup 2021/2025', None, None), ('CS101', 'CS101', None, None),
])
def test_edition(title, name, year, end):
    assert catalog.edition(title) == (name, year, end)


def test_stable_series_and_multiple_contest_divisions(db):
    cup = str(uuid4())
    ref = registry.register(db, '2026 HEPC', contest_id=cup)
    second = registry.register(db, 'HEPC 2025', url='https://example.com/')
    doc = publish(db, 1, ref, 'A', extra={'contest_import': {'contest_id': cup, 'sources': [
        dict(division_name='MOSS', division_id='x', code='B'), dict(division_name='Open', code='J')]}})
    publish(db, 2, second, 'B')
    for _ in range(2):
        catalog.add_contest(db, 1, doc)
    assert [(r['division'], r['problem_code']) for r in catalog.details(db, 1)['entries']] == [
        ('MOSS', 'B'), ('Open', 'J')]
    assert db.execute("SELECT count(DISTINCT problem_id) FROM problem_source_catalog WHERE series='HEPC'").fetchone()[0] == 2
    assert db.execute("SELECT count(*) FROM source_series").fetchone()[0] == 1
    db.execute("UPDATE publications SET status='pending' WHERE id=1")
    assert not catalog.details(db, 1)['entries']


def test_current_origin_only_and_immutable_documents(db):
    ref = registry.register(db, '2023 KOI')
    doc = publish(db, 1, ref, '스케이트 연습', '[문제](https://koi.or.kr/koi/2023/2/)')
    plan = make_plan(export(db), {}, {}, {})
    assert install(db, plan)['division'] == 1
    assert not install(db, plan)['changes']
    assert json.loads(db.execute('SELECT document FROM publications').fetchone()[0]) == doc
    assert len(catalog.details(db, 1)['entries']) == 3
    db.execute("UPDATE publications SET title='수정'")
    assert len(catalog.details(db, 1)['entries']) == 3
    for target in (ref, registry.register(db, '2025 Different')):
        registry.save(db, doc, dict(label='수정', sources={}, credits=[]), target)
        db.execute("UPDATE publications SET document=?", (json.dumps(doc),))
        entries = catalog.details(db, 1)['entries']
        if target == ref:
            assert len(entries) == 3
        else:
            assert len(entries) == 1 and entries[0]['division'] is None and entries[0]['year'] == 2025


def test_archive_does_not_invent_an_original_contest_or_overwrite_difficulty(db):
    url = 'https://open.kattis.com/problems/coke'
    publish(db, 1, None, '콜라 사기', '[Buying Coke](' + url + ')')
    record = dict(source='kattis', title='Buying Coke', source_url=url, source_difficulty='3.1 - 4.7')
    plan = make_plan(export(db), {'item': record}, {}, {})
    assert install(db, plan)['intervals'] == 1
    assert install(db, plan)['changes'] == 0
    item = catalog.details(db, 1)
    assert item['evidence'][0]['external_id'] == '10626'
    row = item['entries'][0]
    assert row['source_id'] is None and row['year'] is None
    assert (row['difficulty_provider'], row['difficulty_min'], row['difficulty_max']) == ('Kattis', 3.1, 4.7)
    plan['entries'][0]['rating'][1] = 4
    with pytest.raises(ValueError, match='Conflicting rating'):
        install(db, plan)


def test_stale_plan_is_atomic_and_repeated_urls_need_a_manifest(db):
    url = 'https://example.com/exam.pdf'
    ref = registry.register(db, '2016 CCC')
    for pid in [1, 2]:
        publish(db, pid, ref, '한 문제', '[원본](' + url + ')')
    items = {c: dict(source='cemc', year='2016', title=c, source_url=url, problem_code=c) for c in ('S1', 'S2')}
    plan = make_plan(export(db), items, {'p1': 'S1'}, {})
    assert plan['entries'][0]['sections'][0]['code'] == 'S1'
    assert not plan['entries'][1]['sections']
    db.execute("UPDATE publications SET title='수정' WHERE id=2")
    db.commit()
    with pytest.raises(ValueError, match='changed'):
        install(db, plan)
    assert not db.execute('SELECT * FROM source_entries').fetchall()


def test_equivalent_source_titles_and_day_from_archive(db):
    data = {}
    for n, label in enumerate(['BOI 2026, Day 1', '2026 BOI'], start=1):
        ref = db.execute("INSERT INTO problem_sources(title) VALUES(?)", (label,)).lastrowid
        url = f'https://open.kattis.com/problems/test{n}'
        data[n] = dict(source='kattis', title='Test', source_url=url, origin_links=[
            dict(label=f'Baltic Olympiad in Informatics (BOI) 2026, Day {n}',
                 url=f'https://open.kattis.com/problem-sources/boi{n}')])
        publish(db, n, ref, '문제', f'[Test]({url})')
    plan = make_plan(export(db), data, {}, {})
    assert install(db, plan)['series'] == 1
    assert [tuple(r) for r in db.execute('SELECT series,year,stage FROM problem_source_catalog ORDER BY problem_id')] == [
        ('BOI', 2026, 'Day 1'), ('BOI', 2026, 'Day 2')]
    assert export(db)[0]['label'] == 'BOI 2026, Day 1'


def test_one_problem_can_have_different_regional_letters(db):
    from tools.source_catalog_plan import icpc_codes
    page = '\n'.join(f'<a href="../contest/{region}-2025.html"><b>{code}</b> '
                     '<a href="../problem/p.html">Test</a> <a title="https://open.kattis.com/problems/test">'
                     for region, code in [('mcpc', 'D'), ('ncna', 'B')])
    url = 'https://open.kattis.com/problems/test'
    name = 'ICPC NCNA Regionals 2025 2026'
    ref = db.execute("INSERT INTO problem_sources(title) VALUES(?)", (name,)).lastrowid
    publish(db, 1, ref, '테스트', f'[Test]({url})')
    item = dict(source='kattis', source_url=url, title='Test',
                origin_links=[dict(label=name, url='https://open.kattis.com/problem-sources/ncna')])
    plan = make_plan(export(db), {'test': item}, {}, {}, icpc_codes(page))
    install(db, plan)
    row = catalog.details(db, 1)['entries'][0]
    assert (row['year'], row['end_year'], row['problem_code']) == (2025, 2026, 'B')
