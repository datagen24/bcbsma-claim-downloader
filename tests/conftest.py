import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from bcbsma_archive.archive import ArchiveFS  # noqa: E402
from bcbsma_archive.collector import Collector  # noqa: E402
from bcbsma_archive.config import load_settings  # noqa: E402
from bcbsma_archive.db import connect  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    monkeypatch.delenv("BCBSMA_ARCHIVE", raising=False)
    monkeypatch.delenv("BCBSMA_SCHEDULED", raising=False)


@pytest.fixture(autouse=True)
def _no_real_keychain(monkeypatch):
    """No test may read or write the operator's login Keychain. Tests that need a store inject one."""
    import bcbsma_archive.sessionstore as sessionstore

    monkeypatch.setattr(sessionstore, "default_store", lambda: None)


@pytest.fixture
def archive_root(tmp_path) -> Path:
    return tmp_path / "bcbsma-archive"


@pytest.fixture
def settings(archive_root):
    return load_settings(archive_root, {"request_interval_seconds": 1.0, "request_jitter_seconds": 0.0})


@pytest.fixture
def conn(settings):
    c = connect(settings.db_path)
    yield c
    c.close()


@pytest.fixture
def fs(settings):
    f = ArchiveFS(settings.archive_root)
    f.ensure_layout()
    return f


@pytest.fixture
def make_collector(conn, fs, settings):
    def _make(open_session, settings_=None):
        return Collector(conn, fs, settings_ or settings, open_session, rng=random.Random(7))
    return _make
