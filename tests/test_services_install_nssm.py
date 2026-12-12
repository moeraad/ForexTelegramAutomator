"""Install Services must work on a PC where NSSM was never installed.

Regression: the helper called a bare ``nssm`` and crashed with
"[WinError 2] The system cannot find the file specified".
"""
from __future__ import annotations

from pathlib import Path

import pytest

from src.gui.helpers import bootstrap_nssm_install, bootstrap_services_install as bsi


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(bsi, "_nssm_cached", None)


class _Proc:
    returncode = 0
    stdout = ""
    stderr = ""


def _record(monkeypatch, calls: list) -> None:
    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        return _Proc()
    monkeypatch.setattr(bsi.subprocess, "run", fake_run)
    monkeypatch.setattr(bsi, "_service_exists", lambda name: False)
    monkeypatch.setattr(bsi, "info", lambda *a, **k: None)


def _install(tmp_path: Path) -> int:
    return bsi._install_service(
        "CT-X-Api", tmp_path / "runner.exe", ["--service", "api"],
        tmp_path, tmp_path / "logs", tag="api",
    )


def test_uses_nssm_already_on_path(monkeypatch, tmp_path):
    calls: list = []
    _record(monkeypatch, calls)
    monkeypatch.setattr(bootstrap_nssm_install.shutil, "which",
                        lambda name: r"C:\tools\nssm.exe")
    monkeypatch.setattr(bootstrap_nssm_install, "main",
                        lambda: pytest.fail("must not reinstall"))
    assert _install(tmp_path) == 0
    calls = [c for c in calls if c[0] != "sc"]          # sc = permission step
    assert calls and all(c[0] == r"C:\tools\nssm.exe" for c in calls)
    assert calls[0][1:3] == ["install", "CT-X-Api"]


def test_installs_nssm_first_when_missing(monkeypatch, tmp_path):
    calls: list = []
    _record(monkeypatch, calls)
    installed: list[int] = []
    monkeypatch.setattr(bootstrap_nssm_install.shutil, "which", lambda name: None)
    monkeypatch.setattr(bootstrap_nssm_install, "main",
                        lambda: installed.append(1) or 0)
    assert _install(tmp_path) == 0
    assert _install(tmp_path) == 0          # second service: no reinstall
    assert installed == [1]
    expected = str(bootstrap_nssm_install.system_path())
    calls = [c for c in calls if c[0] != "sc"]          # sc = permission step
    assert calls and all(c[0] == expected for c in calls)
    assert expected.lower().endswith(r"system32\nssm.exe")


def test_reports_failure_instead_of_crashing(monkeypatch, tmp_path):
    calls: list = []
    _record(monkeypatch, calls)
    attempts: list[int] = []
    monkeypatch.setattr(bootstrap_nssm_install.shutil, "which", lambda name: None)
    monkeypatch.setattr(bootstrap_nssm_install, "main",
                        lambda: attempts.append(1) or 4)   # copy failed
    assert _install(tmp_path) != 0
    assert _install(tmp_path) != 0
    assert calls == []                      # nothing was run without nssm
    assert attempts == [1]                  # and the error showed once


def test_bundled_nssm_is_shipped():
    assert bootstrap_nssm_install._bundled_path().exists()


# ---- start/stop permission for the logged-on user --------------------------
# Regression: services were installed admin-only, so the (non-admin) GUI's
# `nssm start` failed with "OpenService(): Access is denied".

_DEFAULT_SDDL = (
    "D:(A;;CCLCSWRPWPDTLOCRRC;;;SY)(A;;CCDCLCSWRPWPDTLOCRSDRCWDWO;;;BA)"
    "(A;;CCLCSWLOCRRC;;;IU)(A;;CCLCSWLOCRRC;;;SU)"
)


def test_sddl_gains_start_stop_for_interactive_users():
    out = bsi._sddl_with_user_control(_DEFAULT_SDDL)
    assert "(A;;CCLCSWLOCRRCRPWPDT;;;IU)" in out
    # Nobody else's rights change.
    assert out.replace("(A;;CCLCSWLOCRRCRPWPDT;;;IU)", "(A;;CCLCSWLOCRRC;;;IU)") == _DEFAULT_SDDL


def test_sddl_grant_is_idempotent_and_keeps_audit_section():
    with_sacl = _DEFAULT_SDDL + "S:(AU;FA;CCDCLCSWRPWPDTLOCRSDRCWDWO;;;WD)"
    once = bsi._sddl_with_user_control(with_sacl)
    assert once.endswith("S:(AU;FA;CCDCLCSWRPWPDTLOCRSDRCWDWO;;;WD)")
    assert bsi._sddl_with_user_control(once) == once


def test_sddl_adds_entry_when_interactive_users_absent():
    out = bsi._sddl_with_user_control("D:(A;;CCLCSWRPWPDTLOCRRC;;;SY)")
    assert out == "D:(A;;CCLCSWRPWPDTLOCRRC;;;SY)(A;;CCLCSWLOCRRCRPWPDT;;;IU)"
    assert bsi._sddl_with_user_control("garbage") == "garbage"


def test_install_grants_the_permission(monkeypatch, tmp_path):
    calls: list = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        p = _Proc()
        if cmd[:2] == ["sc", "sdshow"]:
            p = type("P", (), {"returncode": 0, "stdout": "\n" + _DEFAULT_SDDL + "\n", "stderr": ""})()
        return p
    monkeypatch.setattr(bsi.subprocess, "run", fake_run)
    monkeypatch.setattr(bsi, "_service_exists", lambda name: True)   # already installed
    monkeypatch.setattr(bsi, "info", lambda *a, **k: None)
    monkeypatch.setattr(bootstrap_nssm_install.shutil, "which", lambda name: r"C:\tools\nssm.exe")
    assert _install(tmp_path) == 0
    sdset = [c for c in calls if c[:2] == ["sc", "sdset"]]
    assert len(sdset) == 1 and sdset[0][2] == "CT-X-Api"
    assert "RPWPDT;;;IU)" in sdset[0][3]


def test_access_denied_is_explained():
    from src.gui.services import nssm_client
    raw = "Can't open service!\n\nOpenService(): Access is denied."
    assert nssm_client._explain(raw) == nssm_client.ACCESS_DENIED_HINT
    assert "Install Services" in nssm_client.ACCESS_DENIED_HINT
    assert nssm_client._explain("something else") == "something else"
