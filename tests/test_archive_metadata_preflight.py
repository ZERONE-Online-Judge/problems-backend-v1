from contextlib import ExitStack
import struct
import zipfile

import pytest

from problems_service import package_changes, package_reader
from tests.test_zip_safety import archive, zip64


@pytest.mark.parametrize("gate", ["reader", "rebuild"])
@pytest.mark.parametrize("kind", ["understated_count", "zip64_count", "zip64_size", "nul"])
def test_native_package_metadata_is_bounded_before_zipinfo(tmp_path, monkeypatch, gate, kind):
    if kind == "understated_count":
        data = bytearray(archive(("a", "b", "c")))
        struct.pack_into("<HH", data, len(data) - 22 + 8, 1, 1)
    elif kind == "nul":
        data = bytearray(archive(("name",)))
        data[data.index(b"PK\x01\x02") + 47] = 0
    else:
        data = zip64(archive(), count=3 if kind == "zip64_count" else 2,
                     directory_size=20_000_001 if kind == "zip64_size" else None,
                     declared32_count=1)
    path = tmp_path / "untrusted.zip"
    path.write_bytes(data)
    monkeypatch.setattr(package_reader, "MAX_ENTRIES", 2)
    monkeypatch.setattr(zipfile, "ZipFile", lambda *a, **kw: pytest.fail("Allocating parser reached"))
    with pytest.raises(zipfile.BadZipFile), ExitStack() as stack:
        if gate == "reader":
            stack.enter_context(package_reader.open_package(path))
        else:
            package_changes.Native(path, stack)
