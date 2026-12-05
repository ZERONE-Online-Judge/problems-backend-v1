"""Crash-recoverable staging owned by API workers, separate from saved data."""
from contextlib import contextmanager
from pathlib import Path
import shutil
from uuid import uuid4

from fastapi import HTTPException

from .config import settings
from .workspace_registry import WorkspaceRegistry


def registry():
    return WorkspaceRegistry(settings.data_dir/"temporary-workspaces")


def recover():
    outcome = registry().sweep()
    if outcome["failed"] or outcome["invalid"]:
        raise RuntimeError("Owned temporary workspace cleanup is incomplete")
    return outcome


@contextmanager
def directory():
    try:
        recover()
        owner = registry()
    except (OSError, RuntimeError) as error:
        raise HTTPException(503, "이전 임시 자료의 정리를 확인하고 있습니다. 잠시 후 다시 시도하세요.") from error
    path = owner.root/("upload-"+uuid4().hex)
    with owner.lease(path,"editor"):
        try:
            path.mkdir(mode=0o700)
            yield path
        finally:
            # A failed deletion retains the marker for a verified later retry;
            # an active worker's flock prevents another process from sweeping.
            if path.exists():
                shutil.rmtree(path)
