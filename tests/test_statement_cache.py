import zipfile
from types import SimpleNamespace

from problems_service.config import settings
from problems_service import statement_cache as cache


def test_approved_assets_cached_by_package_and_member_without_storing_private_images(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(cache.shutil, "disk_usage", lambda _: SimpleNamespace(free=12 * 1024**3))
    original, updated = tmp_path / "a.zip", tmp_path / "b.zip"
    for archive in (original, updated):
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("a.png", archive.name.encode())
            package.writestr("b.png", b"second")
    path = cache.image_path("a", "a.png")
    assert cache.read_image(original, "a.png", approved=False) == b"a.zip"
    assert not path.exists()
    assert cache.read_image(original, "a.png", approved=True) == b"a.zip"
    assert cache.read_image(original, "b.png", approved=True) == b"second"
    assert cache.read_image(updated, "a.png", approved=True) == b"b.zip"
    path.write_bytes(b"damaged")
    assert cache.read_image(original, "a.png", approved=True) == b"a.zip"
    original.unlink()
    assert cache.read_image(original, "a.png", approved=True) == b"a.zip"
    monkeypatch.setattr(cache.shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    assert cache.read_image(updated, "b.png", approved=True) == b"second"
    assert not cache.image_path("b", "b.png").exists()
