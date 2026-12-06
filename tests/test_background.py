import asyncio
import hashlib
import threading

import pytest

from problems_service import background, db, main, management, rejudging, submissions
from problems_service.config import settings


def test_http_only_startup_is_read_only_and_never_starts_workers(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    db.init_db()
    path = tmp_path / 'problems.sqlite3'
    before = hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns
    signature = background.verify_database()
    monkeypatch.setattr(settings, 'process_role', 'api')
    monkeypatch.setattr(settings, 'schema_signature', signature)
    def forbidden(*args):
        pytest.fail('HTTP standby started initialization or dispatch')
    monkeypatch.setattr(db, 'init_db', forbidden)
    for module in (submissions, management, rejudging):
        monkeypatch.setattr(module, 'dispatch', forbidden)
    async def run():
        async with main.lifespan(main.app):
            assert main.health()['status'] == 'ok'
    asyncio.run(run())
    assert before == (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
    assert not (tmp_path / '.dispatch.lock').exists()


def test_http_standby_rejects_missing_database_without_creating_it(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'data_dir', tmp_path / 'missing')
    with pytest.raises(Exception):
        background.verify_database()
    assert not settings.data_dir.exists()


def test_http_standby_rejects_schema_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    db.init_db()
    with pytest.raises(RuntimeError, match='schema'):
        background.verify_database('0' * 64)


def test_single_worker_ownership_and_graceful_inflight_drain(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    entered = threading.Event()
    finish = threading.Event()
    calls = []
    async def inflight(stop):
        entered.set()
        await asyncio.to_thread(finish.wait)
        calls.append('finished')
        await stop.wait()
    async def idle(stop):
        await stop.wait()
    monkeypatch.setattr(submissions, 'dispatch', inflight)
    monkeypatch.setattr(management, 'dispatch', idle)
    monkeypatch.setattr(rejudging, 'dispatch', idle)
    async def run():
        owner = background.background()
        await owner.__aenter__()
        assert await asyncio.to_thread(entered.wait, 2)
        with pytest.raises(RuntimeError, match='already running'):
            async with background.background():
                pytest.fail('second dispatcher acquired ownership')
        draining = asyncio.create_task(owner.__aexit__(None, None, None))
        await asyncio.sleep(0.02)
        assert not draining.done()
        assert not calls
        finish.set()
        await asyncio.wait_for(draining, 2)
        assert calls == ['finished']
        # Ownership is released only after the old in-flight task finishes.
        async with background.background():
            pass
    asyncio.run(run())
