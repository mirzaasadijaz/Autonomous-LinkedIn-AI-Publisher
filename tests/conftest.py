import os
import socket
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from publisher.config import Settings  # noqa: E402
from publisher.store import Store  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any real socket connection in a test is a bug: fail loudly."""
    def guard(*args, **kwargs):
        raise RuntimeError("network access attempted during tests")
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    s = Store(str(tmp_path / "test.db"), clock=clock)
    yield s
    s.close()


@pytest.fixture
def settings(tmp_path):
    # Credentials are present on purpose: tests must prove that dry-run mode
    # and the pytest guard still prevent any live request.
    return Settings(
        publish_mode="dry_run",
        linkedin_access_token="test-token-abcdef123456",
        linkedin_author_urn="urn:li:person:abc123",
        approver_ids=frozenset({"alice"}),
        approval_ttl_seconds=3600,
        max_revisions=2,
        db_path=str(tmp_path / "test.db"),
    )
