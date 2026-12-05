"""Disk/copy failures must not leave anonymous package staging files."""
from problems_service import core_judge, management
from problems_service.config import settings
from tests.test_management import package, propose, setup


def test_partial_package_copy_is_removed_after_disk_failure(setup, monkeypatch):
    browser, _, _, _, _ = setup
    path = propose(browser)
    raw, validated = package("Copy failure", b"synthetic replacement", count=2)
    response = browser.put(path + "/package", content=raw, headers={"Content-Type": "application/zip"})
    assert response.status_code == 200, response.text
    assert browser.post(path + "/validate").status_code == 202
    monkeypatch.setattr(core_judge, "validate_package", lambda _: validated)
    directory = settings.data_dir / "packages"
    original_paths = set(directory.iterdir())
    def disk_failure(source, target, length):
        target.write(b"partial synthetic package")
        target.flush()
        raise OSError("Synthetic storage write failure")
    monkeypatch.setattr(management.shutil, "copyfileobj", disk_failure)
    assert management.process_validation()
    assert browser.get(path).json()["data"]["status"] == "failed"
    assert set(directory.iterdir()) == original_paths
    assert not list((settings.data_dir / "proposals").rglob("candidate-*.zip"))
