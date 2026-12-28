"""Use the same audience for thread pages, counts, direct actions, files and notifications."""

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
