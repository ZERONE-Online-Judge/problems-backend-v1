"""Run once against the writable worker after the legacy routes have been retired."""
import argparse
from contextlib import closing
import hashlib
import sqlite3


def assignments(db):
    rows = db.execute("SELECT * FROM tier_assignments ORDER BY problem_id").fetchall()
    return len(rows), hashlib.sha256(repr(rows).encode()).hexdigest()


def retire(path, expected_votes, expected_events, expected_assignments):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        before = assignments(db)
        if before[0] != expected_assignments:
            raise ValueError("Unexpected number of base assignments")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables.intersection({"tier_votes", "tier_events"}):
            counts = db.execute("SELECT (SELECT count(*) FROM tier_votes), (SELECT count(*) FROM tier_events)").fetchone()
            if counts != (expected_votes, expected_events):
                raise ValueError("Vote or event count changed. Review the data before retrying.")
            db.execute("DROP TABLE tier_votes")
            db.execute("DROP TABLE tier_events")
        else:
            counts = (0, 0)
        if assignments(db) != before or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("Assignment or database integrity check failed")
        return dict(removed_votes=counts[0], removed_events=counts[1], assignments=before[0], digest=before[1])


def remove_empty_ledger(path):
    # This retired local migration ledger never stores solved.ac's contribution checks.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='contributions'").fetchone():
            if db.execute("SELECT 1 FROM contributions LIMIT 1").fetchone():
                raise ValueError("Preserving non-empty migration ledger")
            db.execute("DROP TABLE contributions")


if __name__ == "__main__":
    from problems_service.config import settings
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("votes", "events", "assignments"):
        parser.add_argument("--expected-" + name, type=int, required=True)
    args = parser.parse_args()
    print(retire(settings.data_dir / "difficulty.sqlite3", **vars(args)))
    remove_empty_ledger(settings.data_dir / "solved-ac.sqlite3")
