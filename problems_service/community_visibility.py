"""Use the same audience for thread pages, counts, direct actions, files and notifications."""

from sqlite3 import Connection
from typing import Annotated

from fastapi import Depends

from .config import settings
from .db import get_db


def community_db(db: Annotated[Connection, Depends(get_db)]):
    # Like the difficulty store, keep board settings across blue/green releases.
    db.execute("ATTACH DATABASE ? AS board", (str(settings.data_dir / "community.sqlite3"),))
    return db


def problem_contributors(db: Connection, problem_id: int, *, include_posts=False):
    # Derive credit from visible questions so hiding or removing a post also
    # removes its attribution. Never expose account identifiers.
    extra = ", post_id" if include_posts else ""
    return [dict(row) for row in db.execute(f"""
        SELECT DISTINCT question_credit AS kind, author_handle AS handle{extra}
        FROM community_posts WHERE problem_id=? AND question_credit IS NOT NULL
          AND post_id NOT IN (SELECT post_id FROM board.hidden_posts)
        ORDER BY kind, handle
    """, (problem_id,))]


# Filter before sorting and paginating. A deleted root is only an anchor for its
# visible replies. A reply to another reply can remain without the target's handle.
PUBLIC_COMMENTS = """(
    SELECT item.* FROM community_comments item
    WHERE item.comment_id NOT IN (SELECT comment_id FROM board.hidden_comments)
      AND (item.root_id IS NULL OR item.root_id NOT IN (SELECT comment_id FROM board.hidden_comments))
      AND (NOT item.deleted OR EXISTS (
          SELECT 1 FROM community_comments child WHERE child.root_id=item.comment_id
          AND child.comment_id NOT IN (SELECT comment_id FROM board.hidden_comments)
      ))
)"""
