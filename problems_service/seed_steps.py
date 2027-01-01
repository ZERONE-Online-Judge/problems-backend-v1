"""Import an ordered public curriculum from stdin. Dry run by default, no overwrites."""
import argparse
import json
import sys

from . import sso
from .auth import ProblemsUser
from .db import connect
from .publications import view
from .workbooks import WorkbookInput, insert_workbook_row


def seed(records, owner, apply=False):
    if not records or not owner.handle:
        raise ValueError("An owner and at least one step are required")
    seen = set()
    created = 0
    with connect() as db:
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        # Keep the introductory steps first in the public recent list as well.
        for step, record in reversed(list(enumerate(records, 1))):
            chapter = record["chapter"].strip()
            problems = record["problems"]
            data = WorkbookInput(title=f"{step:02d}단계 · {record['title']}", description=record["description"],
                                 visibility="public", problem_ids=[str(p["id"]) for p in problems])
            if not chapter or not data.description or seen.intersection(data.problem_ids):
                raise ValueError(f"Missing description or repeated problem at step {step}")
            seen.update(data.problem_ids)
            for problem in problems:
                row = db.execute("SELECT * FROM publications WHERE id=? AND status='approved'",
                                 (problem["id"],)).fetchone()
                if (not row or row["title"] != problem["title"]
                        or (row["revision_number"] or 1) != problem["revision"] or not view(row, db=db)["judging_enabled"]):
                    raise ValueError(f"Changed or unavailable problem {problem['id']}")
            row = db.execute("""SELECT w.*, st.chapter FROM workbook_steps st
                                JOIN workbooks w ON w.id=st.workbook_id WHERE st.step=?""", (step,)).fetchone()
            if row:
                existing = [str(r[0]) for r in db.execute(
                    "SELECT problem_id FROM workbook_problems WHERE workbook_id=? ORDER BY position", (row["id"],))]
                if (row["author_account_id"] != owner.account_id or row["group_id"] or row["visibility"] != "public"
                        or row["chapter"] != chapter or row["title"] != data.title
                        or row["description"] != data.description or existing != data.problem_ids):
                    raise ValueError(f"Conflicting workbook at step {step}")
                continue
            created += 1
            if apply:
                workbook = insert_workbook_row(db, owner, data)
                db.execute("INSERT INTO workbook_steps(step,chapter,workbook_id) VALUES(?,?,?)",
                           (step, chapter, workbook))
    return {"steps": len(records), "problems": len(seen), "new": created, "apply": apply}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--handle", required=True)
    args = parser.parse_args()
    badges = sso.call("operator-badges", {})["badges"]
    account, = [key for key, handle in badges.items() if handle == args.handle]
    print(json.dumps(seed(json.load(sys.stdin), ProblemsUser(account_id=account, handle=args.handle), args.apply)))
