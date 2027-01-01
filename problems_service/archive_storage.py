"""Durable content-addressed ZIPs. Uploads and working directories stay on the data disk."""
import hashlib
import os
import shutil
import tempfile

from fastapi import HTTPException

from .config import settings


def archive_directory():
    root = settings.data_dir
    directory = root / "packages"
    marker = root / ".zoj-archive-uuid"
    # Check standalone imports as well as the HTTP process and dispatcher.
    if settings.archive_uuid or marker.is_file():
        expected = settings.archive_uuid or marker.read_text().strip()
        if (not expected or directory.stat().st_dev == root.stat().st_dev
                or (directory / ".zoj-archive-uuid").read_text().strip() != expected):
            raise RuntimeError("Problems archive volume missing or incorrect")
    return directory


def archive_path(digest):
    return archive_directory() / (digest + ".zip")


def store_archive(path, digest):
    """Stage on the destination filesystem and publish atomically without replacing concurrent uploads."""
    destination = archive_path(digest)
    if not destination.exists():
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".upload-") as staged:
            with path.open("rb") as source:
                shutil.copyfileobj(source, staged, 1024 * 1024)
            staged.flush()
            staged.seek(0)
            if hashlib.file_digest(staged, "sha256").hexdigest() != digest:
                raise HTTPException(409, "업로드한 패키지의 무결성을 확인해 주세요.")
            os.fsync(staged.fileno())
            try:
                os.link(staged.name, destination)
            except FileExistsError:
                pass
            else:
                fd = os.open(destination.parent, os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                return
    with destination.open("rb") as existing:
        if hashlib.file_digest(existing, "sha256").hexdigest() != digest:
            raise HTTPException(409, "저장된 패키지의 무결성을 확인해 주세요.")
