"""Keep published statement images on the data disk, derived from immutable archive entries."""
import hashlib
import os
import shutil
import tempfile

from .config import settings
from .package_reader import open_package


def image_path(digest, member):
    key = hashlib.sha256((digest + "\0" + member).encode()).hexdigest()
    return settings.data_dir / "statement-images" / key[:2] / key


def cache_image(path, data):
    # This is disposable. Neither a full SSD nor a failed cache write should
    # turn a valid image response into a failed request.
    try:
        if shutil.disk_usage(settings.data_dir).free < 5 * 1024**3 + len(data):
            return
        path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            try:
                temp.write(hashlib.sha256(data).digest())
                temp.write(data)
                temp.close()
                os.replace(temp.name, path)
            finally:
                if os.path.exists(temp.name):
                    os.unlink(temp.name)
    except OSError:
        pass


def read_image(archive, member, *, approved):
    path = image_path(archive.stem, member)
    if approved:
        try:
            with path.open("rb") as source:
                checksum = source.read(32)
                content = source.read()
            if hashlib.sha256(content).digest() == checksum:
                return content
        except OSError:
            pass
    with open_package(archive) as package:
        content = package.read(member)
    if approved:
        cache_image(path, content)
    return content
