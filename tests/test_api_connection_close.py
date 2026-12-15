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


# ---- access-log noise filter ---------------------------------------------

import logging  # noqa: E402

import pytest  # noqa: E402

from src.api import QuietPollFilter  # noqa: E402


def _rec(method, path, status):
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:5000", method, path, "1.1", status),
        None,
    )


@pytest.mark.parametrize("method,path,status,kept", [
    ("GET", "/health", 200, False),
    ("GET", "/actions?status=sent", 200, False),
    ("GET", "/positions?status=open&limit=500", 200, False),
    ("GET", "/settings/kill_switch", 200, False),
    ("GET", "/actions/latest_open_evaluation", 404, False),
    ("POST", "/market/price", 200, True),       # heartbeat stays visible
    ("POST", "/actions/22/claim", 200, True),
    ("POST", "/actions/22/result", 200, True),
    ("GET", "/actions?status=sent", 500, True),  # errors stay visible
    ("GET", "/settings/kill_switch", 401, True),
    ("GET", "/positions/last_closed?symbol=XAUUSD", 200, True),
])
def test_quiet_poll_filter(method, path, status, kept):
    assert QuietPollFilter().filter(_rec(method, path, status)) is kept
