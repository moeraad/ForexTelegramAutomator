"""Clear logs: wipe every app log, keep today's AI spend, restart services."""
import json
import logging
import zipfile
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

from src.gui.services import clear_logs as cl

NOW = datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc)


def _logs(tmp_path, name="dest_a"):
    d = tmp_path / name / "logs"
    d.mkdir(parents=True)
    for f in ("system.log", "system.log.1", "trades.log", "api_http.log",
              "nssm-api.out.log", "nssm-api.err.log",
              "nssm-api.out-20261214T101500.123.log"):
        (d / f).write_text("old line\n", encoding="utf-8")
    (d / "ai_calls.jsonl").write_text(
        json.dumps({"ts": "2026-12-14T23:59:00+00:00", "cost": 1.0}) + "\n"
        + json.dumps({"ts": "2026-12-15T08:00:00+00:00", "cost": 0.25}) + "\n"
        + "not json\n",
        encoding="utf-8",
    )
    (d / "keep_me.txt").write_text("not a log", encoding="utf-8")
    return d


class FakeServices:
    def __init__(self, running):
        self.running = set(running)
        self.calls = []

    def is_running(self, s):
        return s in self.running

    def stop(self, s):
        self.calls.append(("stop", s))
        self.running.discard(s)
        return True, ""

    def start(self, s):
        self.calls.append(("start", s))
        self.running.add(s)
        return True, ""


def _run(dirs, svc, archive_dir=None, services=("api", "bot", "listener")):
    return cl.clear_logs(
        dirs, list(services), archive_dir=archive_dir,
        is_running=svc.is_running, stop=svc.stop, start=svc.start,
        sleep=lambda s: None, now=NOW, stop_timeout_sec=0,
    )


def test_deletes_every_log_and_keeps_other_files(tmp_path):
    d = _logs(tmp_path)
    res = _run([d], FakeServices([]))
    names = sorted(p.name for p in d.iterdir())
    # system.log is re-created with the fresh-start stamp.
    assert names == ["ai_calls.jsonl", "keep_me.txt", "system.log"]
    assert "fresh start" in (d / "system.log").read_text(encoding="utf-8")
    assert res.ok and len(res.deleted) == 7


def test_keeps_only_todays_ai_calls_so_the_budget_brake_still_counts(tmp_path):
    d = _logs(tmp_path)
    res = _run([d], FakeServices([]))
    lines = (d / "ai_calls.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["cost"] == 0.25
    assert res.ai_lines_kept == 1


def test_stops_running_services_then_restarts_only_those(tmp_path):
    d = _logs(tmp_path)
    svc = FakeServices(["api", "listener"])
    res = _run([d], svc)
    assert svc.calls == [("stop", "api"), ("stop", "listener"),
                         ("start", "api"), ("start", "listener")]
    assert svc.running == {"api", "listener"}
    assert res.ok


def test_restarts_services_even_if_clearing_raises(tmp_path, monkeypatch):
    d = _logs(tmp_path)
    svc = FakeServices(["api"])

    def boom(*a, **k):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(cl, "clear_log_dir", boom)
    try:
        _run([d], svc)
    except RuntimeError:
        pass
    assert svc.running == {"api"}


def test_service_that_will_not_stop_is_reported_and_not_restarted(tmp_path):
    d = _logs(tmp_path)

    class Stuck(FakeServices):
        def stop(self, s):
            self.calls.append(("stop", s))
            return False, "access denied"

    svc = Stuck(["api"])
    res = _run([d], svc)
    assert res.not_stopped == ["api: access denied"]
    assert ("start", "api") not in svc.calls


def test_open_python_log_is_emptied_in_place_and_keeps_working(tmp_path):
    d = _logs(tmp_path)
    log = logging.getLogger("clear_logs_test")
    h = RotatingFileHandler(d / "system.log", maxBytes=10_000_000, backupCount=2,
                            encoding="utf-8")
    log.addHandler(h)
    log.propagate = False
    try:
        log.warning("before clear")
        _run([d], FakeServices([]))
        log.warning("after clear")
        h.flush()
        text = (d / "system.log").read_text(encoding="utf-8")
        assert "before clear" not in text and "old line" not in text
        assert "after clear" in text
        assert "\x00" not in text
    finally:
        log.removeHandler(h)
        h.close()


def test_archive_zips_every_log_before_deleting(tmp_path):
    a = _logs(tmp_path, "dest_a")
    b = _logs(tmp_path, "dest_b")
    res = _run([a, b], FakeServices([]), archive_dir=tmp_path / "arch")
    assert res.archive is not None and res.archive.name == "logs-20261215-093000.zip"
    with zipfile.ZipFile(res.archive) as zf:
        names = set(zf.namelist())
    assert "dest_a/logs/system.log" in names and "dest_b/logs/ai_calls.jsonl" in names
    assert "dest_a/logs/keep_me.txt" not in names


def test_is_log_file():
    from pathlib import Path
    yes = ["system.log", "system.log.3", "nssm-bot.err.log",
           "nssm-api.out-20261214T101500.123.log", "ai_calls.jsonl"]
    no = ["profile.json", "copytrades.db", "notes.txt", "x.jsonl"]
    assert all(cl.is_log_file(Path(n)) for n in yes)
    assert not any(cl.is_log_file(Path(n)) for n in no)
