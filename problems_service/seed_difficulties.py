"""One-time import of reviewed tier assignments. Dry run by default, no overwrites."""
import argparse
import json
import sys

from .db import connect, now
from .difficulty import grade, MAX_LEVEL, store


def seed(records, apply=False):
    with connect() as main, store(write=True) as db:
        main.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        catalog = {pid: (revision or 1, title, original) for pid, revision, title, original in main.execute(
            "SELECT id,revision_number,title,json_extract(document,'$.difficulty') FROM publications WHERE status='approved'")}
        if not records or len(records) != len(catalog) or {r["id"] for r in records} != set(catalog):
            raise ValueError("Expected one record per published problem")
        existing = {row[0]: tuple(row) for row in db.execute(
            "SELECT problem_id,seed_revision,level,provisional,basis,relation,boj FROM tier_assignments")}
        prepared = []
        confirmed = 0
        for record in records:
            pid, level, basis = record["id"], record["level"], record["basis"]
            relation, boj = record["relation"], record["boj"]
            if catalog[pid] != (record["revision"], record["title"], None):
                raise ValueError(f"Publication changed: {pid}")
            if (type(level) is not int or not 1 <= level <= MAX_LEVEL or record["grade"] != grade(level)
                    or basis not in ("백준 대조", "풀이 검토", "모델")):
                raise ValueError(f"Invalid assignment: {pid}")
            match = basis == "백준 대조"
            if match and (relation not in ("예제 대조", "동일 문제 추정") or not boj or level != record["bojLevel"]):
                raise ValueError(f"Unverified reference: {pid}")
            confirmed += int(match)
            values = (pid, record["revision"], level, int(not match), basis, relation, boj)
            if pid in existing:
                if values != existing[pid]:
                    raise ValueError(f"Conflicting assignment: {pid}")
            else:
                prepared.append(values)
        if apply:
            stamp = now()
            db.executemany("""INSERT INTO tier_assignments
                (problem_id,seed_revision,level,provisional,basis,relation,boj,assigned_at)
                VALUES(?,?,?,?,?,?,?,?)""", (row + (stamp,) for row in prepared))
        return {"confirmed": confirmed, "provisional": len(records)-confirmed, "new": len(prepared), "apply": apply}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    print(json.dumps(seed(json.load(sys.stdin), parser.parse_args().apply)))
