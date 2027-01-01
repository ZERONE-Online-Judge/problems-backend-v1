"""Export public source fields or apply a reviewed, additive catalog plan."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from problems_service import source_catalog as catalog
from problems_service.config import settings
from tools.source_catalog_plan import key_for


def rows(db):
    for row in db.execute("""SELECT p.id,p.source_id,p.title,s.title AS label,s.url,s.contest_id,
                              a.source_id AS ref,a.sources,json_extract(p.document,'$.contest_import') AS contest,
                              a.id AS attribution_id
                              FROM publications p
                              LEFT JOIN problem_attributions a ON a.id=json_extract(p.document,'$.attribution_id')
                              LEFT JOIN problem_sources s ON s.id=a.source_id
                              WHERE p.status='approved' ORDER BY p.id"""):
        item = dict(row)
        item['sources'] = json.loads(item['sources'] or '{}')
        yield item


def export(db):
    return [{k: item[k] for k in ('id', 'source_id', 'title', 'label', 'url', 'contest_id', 'sources')}
            for item in rows(db)]


def summary(db):
    counts = db.execute("""SELECT count(DISTINCT problem_id),count(DISTINCT source_id),count(DISTINCT series_id),
                    count(DISTINCT CASE WHEN year IS NOT NULL THEN problem_id END),
                    count(DISTINCT CASE WHEN stage != '' THEN problem_id END),
                    count(DISTINCT CASE WHEN division != '' THEN problem_id END),
                    count(DISTINCT CASE WHEN problem_code != '' THEN problem_id END),
                    count(DISTINCT CASE WHEN event_type != '' THEN problem_id END),
                    count(DISTINCT CASE WHEN difficulty_min IS NOT NULL THEN problem_id END),
                    count(DISTINCT CASE WHEN difficulty_min < difficulty_max THEN problem_id END)
                    FROM problem_source_catalog""").fetchone()
    return dict(zip(('problems', 'sources', 'series', 'year', 'stage', 'division', 'code',
                     'type', 'difficulty', 'intervals'), counts))


def install(db, plan):
    """Use a single transaction, including DDL. Never modify an existing publication."""
    if db.in_transaction:
        raise ValueError('Expected idle connection')
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    with db:
        db.executescript('BEGIN IMMEDIATE;\n' + catalog.SCHEMA)
        totals = db.total_changes
        for row, entry in zip(rows(db), plan['entries'], strict=True):
            pid, ref = row['id'], row['ref']
            if pid != entry['id'] or key_for(row) != entry['key']:
                raise ValueError(f'Publication or source changed for {pid}')
            if ref is not None:
                label = row['label']
                if not row['contest_id'] and not row['url']:
                    label = plan['aliases'].get(label, label)
                catalog.ensure_edition(db, ref, label)
                if row['contest_id'] and row['contest']:
                    catalog.add_contest(db, pid, dict(attribution_id=row['attribution_id'],
                                                     contest_import=json.loads(row['contest'])))
                for section in entry['sections']:
                    if section.get('reference_url') and not section['reference_url'].startswith('https://'):
                        raise ValueError('Invalid origin link')
                    catalog.add_entry(db, pid, ref, **section)
            if entry.get('rating'):
                rating = [ref, *entry['rating']]
                db.execute("""INSERT INTO source_ratings(problem_id,source_id,provider,low,high)
                              VALUES(?,?,?,?,?) ON CONFLICT(problem_id) DO NOTHING""", [pid, *rating])
                if list(db.execute("SELECT source_id,provider,low,high FROM source_ratings WHERE problem_id=?",
                                   (pid,)).fetchone()) != rating:
                    raise ValueError(f'Conflicting rating for {pid}')
            for evidence in entry['evidence']:
                db.execute("INSERT INTO source_evidence VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING", [pid, *evidence])
        for table in ('source_editions', 'source_sections', 'source_entries', 'source_ratings', 'source_evidence'):
            if db.execute(f'PRAGMA foreign_key_check({table})').fetchone():
                raise ValueError(f'Broken references in {table}')
        result = summary(db)
        if result['problems'] != len(plan['entries']):
            raise ValueError('Invalid catalog coverage')
        return dict(changes=db.total_changes - totals, **result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path)
    parser.add_argument('--apply', metavar='REVIEWED_SHA256')
    parser.add_argument('--backup', type=Path)
    args = parser.parse_args()
    path = (settings.data_dir / 'problems.sqlite3').resolve()
    if args.apply and (not args.plan or not args.backup):
        parser.error('Applying requires --plan and a new --backup path')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as live:
        live.row_factory = sqlite3.Row
        if not args.plan:
            print(json.dumps(export(live), ensure_ascii=False))
            return
        content = args.plan.read_bytes()
        plan = json.loads(content)
        digest = hashlib.sha256(content).hexdigest()
        if args.apply:
            if digest != args.apply:
                raise ValueError('Plan digest mismatch')
            args.backup.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(args.backup)) as backup:
                live.backup(backup, pages=1024)
                if backup.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise ValueError('Invalid backup')
            with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db:
                result = install(db, plan)
        else:
            with closing(sqlite3.connect('')) as trial:
                live.backup(trial, pages=1024)
                result = install(trial, plan)
                if install(trial, plan)['changes']:
                    raise ValueError('Plan is not idempotent')
    print(json.dumps(dict(sha256=digest, **result)))


if __name__ == '__main__':
    main()
