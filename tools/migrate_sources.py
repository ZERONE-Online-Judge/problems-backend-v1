"""Move legacy publication sources to the Problems registry in two compatible steps."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from contextlib import closing

from problems_service import attribution, catalog_sources, source_registry
from problems_service.config import settings


def migrate(db, phase, *, expected=None):
    """Stage preserves legacy readers. Compact runs after both colors read references."""
    if db.in_transaction or phase not in ("stage", "compact"):
        raise ValueError("Run on an idle connection with a known phase")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    digest = hashlib.sha256()
    updated = count = 0
    with db:
        db.executescript("BEGIN IMMEDIATE;\n" + source_registry.SCHEMA)
        for row in db.execute("""SELECT id, source_kind, source_id, current_revision_id, digest, document
                                 FROM publications ORDER BY id"""):
            count += 1
            raw = json.loads(row["document"])
            doc = json.loads(row["document"])
            key = doc.get("attribution_id")
            if not key:
                if phase == "compact":
                    raise ValueError(f"Missing source reference on problem {row['id']}")
                label = catalog_sources.source_label(row, doc)
                source_registry.migrate_one(db, row, doc, label)
                expected_info = attribution.separate(json.loads(row["document"]))
                ref = source_registry.reference(db, doc)
                if (ref and ref["title"]) != label:
                    raise ValueError(f"Source label mismatch on problem {row['id']}")
                candidate = dict(raw, attribution_id=doc["attribution_id"])
            else:
                # Only remove a redundant note or inline metadata if it round-trips.
                expected_info = attribution.separate(doc)
                doc.pop("attribution")
                if raw == doc:
                    expected_info = None
                candidate = raw if phase == "stage" else doc
            stored = source_registry.load(db, doc)
            if expected_info is not None and expected_info != stored:
                raise ValueError(f"Attribution mismatch on problem {row['id']}")
            if candidate != raw:
                updated += 1
                db.execute("UPDATE publications SET document=? WHERE id=?",
                           (json.dumps(candidate, ensure_ascii=False, separators=(",", ":")), row["id"]))
            digest.update(json.dumps([row["id"], row["current_revision_id"], row["digest"], doc,
                                      source_registry.reference(db, doc), stored], sort_keys=True).encode())
        result = dict(count=count, updated=updated, projection=digest.hexdigest())
        if expected is not None and result["projection"] != expected:
            raise ValueError("Publication set changed after rehearsal")
    return result


def snapshot(target):
    with closing(sqlite3.connect((settings.data_dir / "problems.sqlite3").as_uri() + "?mode=ro",
                                 uri=True)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst, pages=1024)
        if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Invalid backup")


TABLES = ("problem_sources", "problem_attributions", "problem_credit_accounts", "problem_credits",
          "source_series", "source_editions")


def install(db, original, trial):
    """Copy a checked plan in one short write transaction, rejecting concurrent edits."""
    if db.in_transaction:
        raise ValueError("An idle connection is required")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("ATTACH DATABASE ? AS baseline", (original.resolve().as_uri() + "?mode=ro",))
    db.execute("ATTACH DATABASE ? AS planned", (trial.resolve().as_uri() + "?mode=ro",))
    with db:
        db.executescript("BEGIN IMMEDIATE;\n" + source_registry.SCHEMA)
        if db.execute("""
            SELECT (SELECT count(*) FROM main.publications) != (SELECT count(*) FROM baseline.publications)
                OR EXISTS (
                    SELECT 1 FROM main.publications p LEFT JOIN baseline.publications b USING(id)
                    WHERE b.id IS NULL OR p.current_revision_id IS NOT b.current_revision_id
                       OR p.source_id IS NOT b.source_id OR p.source_kind IS NOT b.source_kind
                       OR p.digest IS NOT b.digest OR p.document IS NOT b.document
                )
        """).fetchone()[0]:
            raise ValueError("The live publication set changed during preparation")
        for table in TABLES:
            exists = db.execute("SELECT 1 FROM baseline.sqlite_master WHERE type='table' AND name=?",
                                (table,)).fetchone()
            if exists:
                for left, right in (("main", "baseline"), ("baseline", "main")):
                    if db.execute(f"SELECT * FROM {left}.{table} EXCEPT SELECT * FROM {right}.{table} LIMIT 1").fetchone():
                        raise ValueError("The live registry changed during preparation")
            elif db.execute(f"SELECT 1 FROM main.{table} LIMIT 1").fetchone():
                raise ValueError("The live registry was initialized during preparation")
            db.execute(f"INSERT INTO main.{table} SELECT * FROM planned.{table} EXCEPT SELECT * FROM main.{table}")
        db.execute("""UPDATE main.publications AS p
                      SET document=(SELECT document FROM planned.publications WHERE id=p.id)
                      WHERE p.document IS NOT (SELECT document FROM planned.publications WHERE id=p.id)""")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", choices=["stage", "compact"])
    parser.add_argument("--expect")
    parser.add_argument("--backup-dir", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    directory = args.backup_dir
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    path = directory / "before.sqlite3"
    snapshot(path)
    catalog = settings.data_dir / "catalog-sources.json"
    if catalog.exists():
        (directory / catalog.name).write_bytes(catalog.read_bytes())
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        plan = Path(tmp) / "trial.db"
        with closing(sqlite3.connect(path)) as orig, closing(sqlite3.connect(plan)) as trial:
            orig.backup(trial)
            if args.apply:
                if not args.expect:
                    parser.error("--apply requires --expect")
                result = migrate(trial, args.apply, expected=args.expect)
            else:
                stage = migrate(trial, "stage")
                compact = migrate(trial, "compact", expected=stage["projection"])
                repeated = migrate(trial, "compact", expected=stage["projection"])
                if repeated["updated"]:
                    raise ValueError("Non-idempotent migration")
                print(json.dumps(dict(stage=stage, compact=compact, repeated=repeated)))
                return
        with closing(sqlite3.connect((settings.data_dir / "problems.sqlite3").as_uri() + "?mode=rw",
                                     uri=True, timeout=20)) as db:
            install(db, path, plan)
        print(json.dumps(result))


if __name__ == "__main__":
    main()
