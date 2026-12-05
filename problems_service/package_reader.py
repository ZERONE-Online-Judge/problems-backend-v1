"""Read immutable native packages with the same bounded metadata preflight."""
from contextlib import contextmanager
import zipfile

from .zip_safety import preflight_zip

MAX_ARCHIVE = 2 * 1024**3
MAX_ENTRIES = 20_000


@contextmanager
def open_package(path):
    with open(path, "rb") as source:
        source.seek(0, 2)
        if source.tell() > MAX_ARCHIVE:
            raise zipfile.BadZipFile("Problem archive exceeds 2 GiB")
        source.seek(0)
        preflight_zip(source, max_entries=MAX_ENTRIES,
                      max_directory_bytes=MAX_ENTRIES * 1024)
        with zipfile.ZipFile(source) as archive:
            yield archive
