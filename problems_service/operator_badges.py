"""Service operator marks for display only. Never grant access from this cache."""
from threading import Lock
from time import monotonic

from fastapi import HTTPException

from . import sso

# The service handle is a display rule, independent of staff permissions.
SERVICE_HANDLE = "admin"
# IS NOT keeps legacy submissions whose author handle was not recorded.
PUBLIC_AUTHOR_SQL = f"submissions.author_handle IS NOT '{SERVICE_HANDLE}' COLLATE NOCASE"

_lock = Lock()
_snapshot: tuple[float, dict[str, str]] = (0, {})


def _operators() -> dict[str, str]:
    global _snapshot
    if not sso.enabled():
        return {}
    expires, accounts = _snapshot
    if expires > monotonic():
        return accounts
    with _lock:
        expires, accounts = _snapshot
        if expires > monotonic():
            return accounts
        try:
            data = sso.call("operator-badges", {}).get("badges")
        except HTTPException:
            data = None
        if isinstance(data, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
            _snapshot = (monotonic() + 30, data)
        else:
            # A missing badge must not interrupt ordinary reads or retain revoked marks.
            _snapshot = (monotonic() + 5, {})
        return _snapshot[1]


def change_actor(account_id, handle=None):
    if not account_id:
        return None
    if account_id.startswith("system:"):
        return {"account_id": account_id, "display_name": account_id}
    username = handle or _operators().get(account_id)
    return {"account_id": account_id, "username": username, "display_name": username or account_id}


def badge(account_id, handle) -> dict:
    # A historical handle may since have been claimed by a different user.
    if account_id and handle and _operators().get(account_id) == handle:
        return {"service_admin": True}
    return {}


def marked_row(row, handle="handle", identity="account_id") -> dict:
    """Hide the extra identity column used to match a projected row."""
    public = dict(row)
    public.update(badge(public.pop(identity), public[handle]))
    return public
