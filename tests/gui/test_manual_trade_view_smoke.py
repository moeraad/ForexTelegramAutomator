# tests/gui/test_manual_trade_view_smoke.py
import pytest

pytest.importorskip("PySide6")


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


def test_chart_panel_instantiates_and_sets_candles(qapp):
    from src.gui.views.manual_trade_chart import ChartPanel
    panel = ChartPanel()
    bars = [
        {"t": "2026-06-09T10:00:00+00:00", "o": 4500, "h": 4505, "l": 4498, "c": 4502, "v": 10},
        {"t": "2026-06-09T10:15:00+00:00", "o": 4502, "h": 4508, "l": 4501, "c": 4507, "v": 12},
    ]
    panel.set_candles(bars)          # must not raise
    panel.set_live_price(4506.0)     # must not raise
    panel.arm_order_lines(entry=4503.0, line_a=4530.0, line_b=4490.0)
    entry, a, b = panel.line_values()
    assert entry == 4503.0
    assert {a, b} == {4530.0, 4490.0}


def test_chart_panel_zoom_controls_do_not_raise(qapp):
    from src.gui.views.manual_trade_chart import ChartPanel
    panel = ChartPanel()
    bars = [
        {"t": f"2026-06-09T10:{m:02d}:00+00:00", "o": 4500 + i, "h": 4505 + i,
         "l": 4498 + i, "c": 4502 + i, "v": 10}
        for i, m in enumerate(range(0, 50))
    ]
    panel.set_candles(bars)
    # Every zoom affordance must be callable without raising.
    panel.zoom_in()
    panel.zoom_out()
    panel.show_latest()
    panel.reset_view()
    # Calling the controls before any data arrived must also be safe.
    empty = ChartPanel()
    empty.zoom_in()
    empty.reset_view()
    empty.show_latest()


def _fake_stack(tmp_path):
    from src.db import connect, init_schema
    db = tmp_path / "stack.db"
    conn = connect(str(db))
    init_schema(conn)
    conn.execute("INSERT INTO settings(key,value) VALUES('account_balance','1000')")
    conn.commit()
    conn.close()

    class _Stack:
        db_path = db
        api_url = "http://127.0.0.1:8766"
        name = "TEST"
    return _Stack()


def test_manual_trade_view_instantiates(qapp, tmp_path):
    from src.gui.views.manual_trade_view import ManualTradeView
    view = ManualTradeView(_fake_stack(tmp_path))
    assert view is not None
    # recompute with no armed lines must not raise
    view._recompute()


def test_manual_trade_view_computes_lot_when_armed(qapp, tmp_path):
    from src.gui.views.manual_trade_view import ManualTradeView
    view = ManualTradeView(_fake_stack(tmp_path))
    view._chart.arm_order_lines(entry=4500.0, line_a=4530.0, line_b=4490.0)
    view._side = "BUY"
    view._recompute()
    # balance 1000, default lot_per_100 0.01 -> base 0.10, well above min
    assert view._last_sizing is not None
    assert view._last_sizing.final_lot > 0


# ---- market polling must never block the UI thread -------------------------

def _wait_until(qapp, cond, timeout=5.0):
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def _slow_fetch(monkeypatch, delay, calls):
    """Replace the network fetch with a slow fake that records its calls."""
    import time
    from src.gui.views import manual_trade_view as mtv

    def fake(api_base, timeframe, timeout=3.0):
        calls.append(timeframe)
        time.sleep(delay)
        return mtv.MarketSnapshot(
            timeframe=timeframe,
            bars=[{"t": "2026-06-09T10:00:00+00:00", "o": 1, "h": 2,
                   "l": 0.5, "c": 1.5, "v": 1}],
            mid=4500.5,
        )
    monkeypatch.setattr(mtv, "fetch_market", fake)


def test_fetch_market_unreachable_api_returns_empty_snapshot():
    import socket
    from src.gui.views.manual_trade_view import fetch_market
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens here now
    snap = fetch_market(f"http://127.0.0.1:{port}", "H1", timeout=0.5)
    assert snap.timeframe == "H1"
    assert snap.bars is None and snap.mid is None


def test_fetch_market_parses_candles_and_mid():
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from src.gui.views.manual_trade_view import fetch_market

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.startswith("/market/candles"):
                body = {"bars": [{"t": "x", "o": 1, "h": 2, "l": 0, "c": 1, "v": 1}]}
            else:
                body = {"bid": 4500.0, "ask": 4501.0}
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        snap = fetch_market(f"http://127.0.0.1:{srv.server_port}", "M15")
    finally:
        srv.shutdown()
    assert snap.bars is not None and len(snap.bars) == 1
    assert snap.mid == 4500.5


def test_hidden_view_does_not_poll(qapp, tmp_path, monkeypatch):
    calls: list[str] = []
    _slow_fetch(monkeypatch, 0.0, calls)
    from src.gui.views.manual_trade_view import ManualTradeView
    view = ManualTradeView(_fake_stack(tmp_path))  # built but never shown
    qapp.processEvents()
    assert not view._poll.isActive()
    assert view._fetcher is None
    assert calls == []


def test_refresh_does_not_block_ui_thread(qapp, tmp_path, monkeypatch):
    import time
    calls: list[str] = []
    _slow_fetch(monkeypatch, 1.0, calls)
    from src.gui.views.manual_trade_view import ManualTradeView
    view = ManualTradeView(_fake_stack(tmp_path))
    t0 = time.perf_counter()
    view.show()  # showEvent kicks the first fetch
    qapp.processEvents()
    assert time.perf_counter() - t0 < 0.5, "fetch ran on the UI thread"
    assert view._poll.isActive()
    assert _wait_until(qapp, lambda: view._live_price == 4500.5)
    assert _wait_until(qapp, lambda: view._fetcher is None)
    view.hide()
    assert not view._poll.isActive()


def test_overlapping_refreshes_are_coalesced(qapp, tmp_path, monkeypatch):
    calls: list[str] = []
    _slow_fetch(monkeypatch, 0.3, calls)
    from src.gui.views.manual_trade_view import ManualTradeView
    view = ManualTradeView(_fake_stack(tmp_path))
    view.show()
    # Three more requests while the first is in flight -> exactly one rerun.
    view._refresh_market()
    view._refresh_market()
    view._on_tf_changed("H1")
    assert _wait_until(qapp, lambda: len(calls) >= 2 and view._fetcher is None)
    view.hide()
    assert calls == ["M15", "H1"]


def test_candles_for_a_stale_timeframe_are_ignored(qapp, tmp_path):
    from src.gui.views.manual_trade_view import ManualTradeView, MarketSnapshot
    view = ManualTradeView(_fake_stack(tmp_path))
    drawn: list = []
    view._chart.set_candles = lambda bars: drawn.append(bars)  # type: ignore[method-assign]
    view._timeframe = "H1"
    view._on_market(MarketSnapshot(timeframe="M15", bars=[{"t": "x"}], mid=4400.0))
    assert drawn == []                 # wrong timeframe: chart untouched
    assert view._live_price == 4400.0  # price still applies
    view._on_market(MarketSnapshot(timeframe="H1", bars=[{"t": "y"}], mid=None))
    assert drawn == [[{"t": "y"}]]
    assert view._live_price == 4400.0  # a failed price fetch keeps the last one
