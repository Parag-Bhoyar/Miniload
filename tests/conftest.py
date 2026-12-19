"""Shared pytest fixtures for MiniLoad tests."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from miniload.config import Settings
from miniload.db import init_db, make_engine, make_session_factory
from miniload.target.app import app as target_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def local_target_url() -> str:
    """Spin up the real MiniLoad FastAPI target server on a free localhost port."""
    port = _find_free_port()
    config = uvicorn.Config(target_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)

    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=3.0)


@pytest.fixture()
def test_db(tmp_path: Path):
    """Provide an isolated SQLite database engine & session factory."""
    db_file = tmp_path / "miniload_test.db"
    url = f"sqlite:///{db_file.as_posix()}"
    engine = make_engine(url)
    init_db(engine)
    sf = make_session_factory(engine)
    yield url, sf
    engine.dispose()


@pytest.fixture()
def test_settings(test_db):
    url, _ = test_db
    return Settings(
        database_url=url,
        api_keys="test-secret-key",
        allowed_hosts="127.0.0.1,localhost,target",
        ownership_token="miniload-local-owner-token",
        require_ownership_token=True,
        worker_stale_sec=2.0,
        stop_timeout_sec=3.0,
        run_grace_sec=1.0,
        reaper_interval_sec=0.2,
    )
