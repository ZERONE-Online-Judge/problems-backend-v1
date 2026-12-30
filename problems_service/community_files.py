"""Public board attachments. Only committed rows have a public download URL."""
import logging
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from pathlib import Path
from sqlite3 import Connection
from time import monotonic, time
from uuid import uuid4

from imageio_ffmpeg import get_ffmpeg_exe
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS community_files (
    file_id TEXT PRIMARY KEY,
    post_id TEXT NOT NULL REFERENCES community_posts(post_id) ON DELETE CASCADE,
    comment_id TEXT REFERENCES community_comments(comment_id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS community_files_post ON community_files(post_id, comment_id);
CREATE INDEX IF NOT EXISTS community_files_comment ON community_files(comment_id);
CREATE INDEX IF NOT EXISTS community_files_owner ON community_files(owner);
"""

MIB = 1024 * 1024
MAX_FILES = 5
MAX_BYTES = 200 * MIB
_CONVERSIONS = BoundedSemaphore(2)
MAX_STORED = 500 * MIB
TEXT_TYPES = set("txt md csv in out log json c h cpp hpp cc py rs java kt js ts go cs rb swift".split())
MAGIC = {
    "pdf": ("application/pdf", b"%PDF-"),
    "zip": ("application/zip", (b"PK\x03\x04", b"PK\x05\x06")),
}


def directory() -> Path:
    return settings.data_dir / "community-files"


@dataclass
class Prepared:
    path: Path
    name: str
    mime: str
    size: int


def prepare(upload: UploadFile, path: Path, deadline: float):
    name = (upload.filename or "").strip()
    if (not name or name.startswith(".") or len(name.encode()) > 240
            or re.search(r'[\\/\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', name)):
        raise HTTPException(422, "파일 이름을 확인해 주세요.")
    ext = Path(name).suffix[1:].lower()
    if not upload.size:
        raise HTTPException(422, "빈 파일은 첨부할 수 없습니다.")
    head = upload.file.read(512)
    upload.file.seek(0)
    if ext in TEXT_TYPES or ext in MAGIC:
        if ext in MAGIC:
            mime, prefix = MAGIC[ext]
            if not head.startswith(prefix):
                raise HTTPException(422, "파일 내용과 확장자가 일치하지 않습니다.")
        else:
            if b"\0" in head:
                raise HTTPException(422, "텍스트 파일 내용을 확인해 주세요.")
            mime = "application/octet-stream"
        with path.open("xb") as stream:
            shutil.copyfileobj(upload.file, stream, length=256 * 1024)
        return Prepared(path, name, mime, upload.size)

    if not _CONVERSIONS.acquire(timeout=5):
        raise HTTPException(503, "다른 미디어를 변환 중입니다. 잠시 후 다시 시도해 주세요.")
    try:
        worker = Path(__file__).with_name("community_transcode.py")
        run = subprocess.run([sys.executable, "-I", str(worker), str(path), get_ffmpeg_exe()],
                             stdin=upload.file, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             timeout=max(1, deadline - monotonic()), env={"LANG": "C.UTF-8"})
    except subprocess.TimeoutExpired:
        raise HTTPException(422, "미디어 변환 시간이 초과되었습니다. 파일 길이나 해상도를 줄여 주세요.") from None
    finally:
        _CONVERSIONS.release()
    if run.returncode == 0:
        for ext, mime in ((".webp", "image/webp"), (".mp4", "video/mp4")):
            result = path.with_suffix(ext)
            if result.exists() and result.stat().st_size > 0:
                return Prepared(result, Path(name).stem + ext, mime, result.stat().st_size)
    raise HTTPException(422, "읽을 수 없는 이미지 또는 영상입니다. 파일 형식과 손상 여부를 확인해 주세요.")


def process(files, save, payload, kwargs):
    # Transform before taking the SQLite writer lock. Renames stay on the same filesystem.
    directory().mkdir(exist_ok=True)
    with TemporaryDirectory(dir=directory(), prefix="prepare-") as tmp:
        deadline = monotonic() + 145
        prepared = [prepare(f, Path(tmp) / str(i), deadline) for i, f in enumerate(files)]
        if sum(f.size for f in prepared) > MAX_BYTES:
            raise HTTPException(413, "변환한 파일이 합계 200MB를 초과합니다.")
        return save(payload=payload, uploads=prepared, **kwargs)


async def multipart(request: Request, model, save, *, admit=None, **kwargs):
    # Authenticate in the route before spooling the body. Keep the JSON route for old clients.
    length = request.headers.get("content-length", "")
    if not length.isdigit() or len(length) > 12 or int(length) > MAX_BYTES + MIB:
        raise HTTPException(413, "첨부파일은 합계 200MB까지 등록할 수 있습니다.")
    async with request.form(max_files=MAX_FILES, max_fields=1) as form:
        files = form.getlist("files")
        if not files or any(not isinstance(f, UploadFile) for f in files):
            raise HTTPException(422, "첨부할 파일을 선택해 주세요.")
        if sum(f.size or 0 for f in files) > MAX_BYTES:
            raise HTTPException(413, "첨부파일은 합계 200MB까지 등록할 수 있습니다.")
        try:
            payload = model.model_validate_json(form.get("payload"))
        except ValidationError:
            raise HTTPException(422, "작성한 내용을 확인해 주세요.") from None
        if admit:
            await run_in_threadpool(admit, payload)
        return await run_in_threadpool(process, files, save, payload, kwargs)


def discard(ids):
    for file_id in ids:
        try:
            (directory() / file_id).unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).exception("Could not remove community file %s", file_id)


def cleanup(db: Connection):
    # Recovery for interrupted uploads or unlinks, restricted to managed IDs.
    folder = directory()
    if folder.is_dir():
        cutoff = time() - 86400
        for file in folder.iterdir():
            try:
                if re.fullmatch("prepare-[a-z0-9_]{8}", file.name) and file.is_dir():
                    if file.stat().st_mtime < cutoff:
                        shutil.rmtree(file, ignore_errors=True)
                    continue
                if not re.fullmatch("[0-9a-f]{32}", file.name):
                    continue
                if file.stat().st_mtime < cutoff and not db.execute(
                    "SELECT 1 FROM community_files WHERE file_id=?", (file.name,)
                ).fetchone():
                    discard([file.name])
            except FileNotFoundError:
                continue


def attach(db, uploads, owner, post_id, comment_id=None):
    if not uploads:
        return
    used = db.execute("SELECT COALESCE(SUM(size),0) FROM community_files WHERE owner=?", (owner,)).fetchone()[0]
    if used + sum(f.size for f in uploads) > MAX_STORED:
        raise HTTPException(413, "계정당 첨부파일 보관 한도는 500MB입니다.")
    created = []
    try:
        directory().mkdir(exist_ok=True)
        for upload in uploads:
            file_id = uuid4().hex
            upload.path.rename(directory() / file_id)
            created.append(file_id)
            db.execute(
                """INSERT INTO community_files(file_id, post_id, comment_id, owner, name, mime, size)
                   VALUES(?,?,?,?,?,?,?)""", (file_id, post_id, comment_id, owner, upload.name, upload.mime, upload.size))
        db.commit()
    except Exception:
        db.rollback()
        discard(created)
        raise


def by_entry(db, post_id, comments=(), include_post=True):
    ids = [row["comment_id"] for row in comments]
    if not ids and not include_post:
        return {}
    terms = ["comment_id IS NULL"] if include_post else []
    if ids:
        terms.append("comment_id IN (" + ",".join("?" for _ in ids) + ")")
    result = {}
    for row in db.execute(
        "SELECT file_id,comment_id,name,mime,size FROM community_files WHERE post_id=? AND (" +
        " OR ".join(terms) + ") ORDER BY rowid", [post_id, *ids],
    ):
        item = dict(row)
        result.setdefault(item.pop("comment_id"), []).append(item)
    return result


def download(db, file_id, request):
    row = db.execute("SELECT * FROM community_files WHERE file_id=?", (file_id,)).fetchone()
    if not row or not (directory() / file_id).is_file():
        raise HTTPException(404, "첨부파일을 찾을 수 없습니다.")
    if "," in request.headers.get("range", ""):
        raise HTTPException(416, "한 번에 하나의 범위만 요청할 수 있습니다.")
    inline = row["mime"].startswith(("image/", "video/"))
    return FileResponse(
        directory() / file_id, media_type=row["mime"], filename=row["name"],
        content_disposition_type="inline" if inline else "attachment",
        headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox",
                 "Cache-Control": "no-store", "Cross-Origin-Resource-Policy": "same-origin"},
    )
