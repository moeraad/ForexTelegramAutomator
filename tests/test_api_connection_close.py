"""Every API reply says Connection: close (MT5 WebRequest 1003 fix, 2026-12-15)."""
from fastapi.testclient import TestClient

from src.api import build_app
from src.db import connect, init_schema


def _client(tmp_path):
    conn = connect(str(tmp_path / "c.db"))
    init_schema(conn)
    return TestClient(build_app(conn))


def test_success_reply_has_connection_close(tmp_path):
    r = _client(tmp_path).get("/health")
    assert r.status_code == 200
    assert r.headers["connection"] == "close"


def test_error_reply_has_connection_close(tmp_path):
    r = _client(tmp_path).get("/actions/latest_open_evaluation")
    assert r.status_code == 404
    assert r.headers["connection"] == "close"


def test_auth_rejection_has_connection_close(tmp_path, monkeypatch):
    from src import config
    monkeypatch.setattr(config, "EA_SHARED_TOKEN", "secret", raising=False)
    r = _client(tmp_path).get("/health")
    assert r.status_code == 401
    assert r.headers["connection"] == "close"
