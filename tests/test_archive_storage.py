import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from problems_service.archive_storage import archive_directory, store_archive
from problems_service.config import settings
from problems_service.core_admin import storage


def test_archive_staged_on_destination_and_never_replaces_existing(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    directory = tmp_path / "packages"
    directory.mkdir()
    path = tmp_path / "original"
    path.write_bytes(b"publication")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    destination = directory / (digest + ".zip")
    original = os.link

    def same_device_only(src, dst):
        assert Path(src).parent == Path(dst).parent == directory
        return original(src, dst)

    monkeypatch.setattr(os, "link", same_device_only)
    store_archive(path, digest)
    ino = destination.stat().st_ino
    store_archive(path, digest)
    assert destination.stat().st_ino == ino
    assert destination.read_bytes() == path.read_bytes()
    destination.write_bytes(b"corrupt")
    with pytest.raises(HTTPException, match="409"):
        store_archive(path, digest)
    with pytest.raises(HTTPException, match="409"):
        store_archive(path, "0" * 64)
    assert destination.read_bytes() == b"corrupt"
    assert list(directory.iterdir()) == [destination]


def test_missing_mount_and_same_device_are_never_counted_twice(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    directory = tmp_path / "packages"
    directory.mkdir()
    assert list(storage()) == ["data_disk"]
    marker = ".zoj-archive-uuid"
    (tmp_path / marker).write_text("expected")
    (directory / marker).write_text("expected")
    with pytest.raises(RuntimeError):
        archive_directory()
    orig = Path.stat
    monkeypatch.setattr(Path, "stat", lambda path, *a, **kw: SimpleNamespace(st_dev=123)
                        if path == directory else orig(path, *a, **kw))
    assert set(storage()) == {"data_disk", "archive_disk"}
    (directory / marker).write_text("different")
    with pytest.raises(RuntimeError):
        archive_directory()
    assert list(storage()) == ["data_disk"]
