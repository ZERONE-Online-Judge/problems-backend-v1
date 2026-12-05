import hashlib
import json
import multiprocessing
from pathlib import Path
import signal

import pytest

from problems_service import temporary_workspaces as staging
from problems_service.config import settings


@pytest.fixture
def root(tmp_path,monkeypatch):
    monkeypatch.setattr(settings,"data_dir",tmp_path)
    return tmp_path


def test_registry_mirror_provenance():
    from problems_service import workspace_registry
    path=Path(workspace_registry.__file__)
    proof=json.loads(path.with_suffix(".provenance.json").read_text())
    assert hashlib.sha256(path.read_bytes()).hexdigest()==proof["sha256"]


def test_success_and_failure_release_temp_paths_and_keep_saved_data(root):
    saved=root/"packages";saved.mkdir();(saved/"original.zip").write_bytes(b"saved")
    for failure in [False,True,False]:
        try:
            with staging.directory() as path:
                (path/"partial.zip").write_bytes(b"temporary")
                assert staging.recover()["active"]==1
                if failure:
                    raise ValueError("Synthetic copy failure")
        except ValueError:
            pass
        assert not path.exists()
        assert staging.recover()=={"removed":0,"active":0,"invalid":0,"failed":0}
    assert (saved/"original.zip").read_bytes()==b"saved"


def test_actual_sigkill_reclaims_only_inactive_marked_upload(root):
    ready=multiprocessing.get_context("fork").Event()
    def worker():
        with staging.directory() as work:
            (work/"partial.zip").write_bytes(b"bounded partial upload")
            ready.set()
            signal.pause()
    process=multiprocessing.get_context("fork").Process(target=worker)
    process.start()
    try:
        assert ready.wait(5)
        owner=staging.registry()
        [crashed]=list(owner.root.glob("upload-*"))
        unknown=owner.root/"legacy-unmarked";unknown.mkdir();(unknown/"keep").write_bytes(b"unknown")
        with staging.directory() as active:
            assert staging.recover()["active"]==2
            process.kill();process.join(timeout=5)
            assert process.exitcode==-signal.SIGKILL
            assert staging.recover()=={"removed":1,"active":1,"invalid":0,"failed":0}
            assert not crashed.exists() and active.exists()
        assert (unknown/"keep").read_bytes()==b"unknown"
        assert not list(owner.directory.glob("*.json"))
    finally:
        if process.is_alive():
            process.kill();process.join(timeout=5)


def test_incomplete_cleanup_blocks_new_uploads_until_verified_retry(root,monkeypatch):
    owner=staging.registry()
    path=owner.root/"upload-synthetic"
    with owner.lease(path,"editor"):
        path.mkdir();(path/"partial").write_bytes(b"partial")
    original=staging.shutil.rmtree
    monkeypatch.setattr(staging.shutil,"rmtree",lambda *_: (_ for _ in ()).throw(OSError("Synthetic filesystem unavailable")))
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as error:
        with staging.directory():
            pytest.fail("Unverified staging cleanup admitted another upload")
    assert error.value.status_code==503 and path.exists()
    monkeypatch.setattr(staging.shutil,"rmtree",original)
    assert staging.recover()["removed"]==1
