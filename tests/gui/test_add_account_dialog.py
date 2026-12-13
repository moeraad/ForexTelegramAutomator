"""Qt smoke tests for the Telethon-aware Add Account dialog.

These tests don't go through real Telethon — they stub the
``TelegramSessionService`` interactions to confirm the dialog wires
its phases (basics → awaiting_code → done) and persists the session
blob to a per-account file on save.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from src import app_config
from src.app_config import AppConfig


def test_dialog_constructs_in_basics_phase(
    qapp, qtbot, monkeypatch, tmp_path: Path,
):
    """Initial state: basics fields enabled, code/password ROWS HIDDEN, OK off.

    Code and 2FA rows are deliberately not part of the form on first
    render — they reveal only when Telegram needs them (Step "phased UI").
    """
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    # Stub the worker thread so the test doesn't actually fire up Telethon.
    from src.gui.services import telegram_session

    class _StubService:
        def __init__(self, parent=None):
            from PySide6.QtCore import QObject, Signal
            class _S(QObject):
                connected = Signal(bool)
                code_sent = Signal(str)
                code_delivery = Signal(object)
                signed_in = Signal()
                password_required = Signal()
                session_snapshot = Signal(str)
                me_ready = Signal(object)
                error = Signal(str, str)
            self._s = _S()
            self.connected = self._s.connected
            self.code_sent = self._s.code_sent
            self.code_delivery = self._s.code_delivery
            self.signed_in = self._s.signed_in
            self.password_required = self._s.password_required
            self.session_snapshot = self._s.session_snapshot
            self.me_ready = self._s.me_ready
            self.error = self._s.error
            self.calls: list = []

        def start_thread(self): pass
        def stop_thread(self): pass
        def connect(self, api_id, api_hash, db_path=None):
            self.calls.append(("connect", api_id, api_hash))
        def send_code(self, phone): self.calls.append(("send_code", phone))
        def sign_in(self, phone, code, h): self.calls.append(("sign_in", code))
        def sign_in_with_password(self, p): self.calls.append(("password", p))
        def fetch_me(self): self.calls.append(("fetch_me",))
        def snapshot_session(self): self.calls.append(("snapshot",))

    monkeypatch.setattr(
        telegram_session, "TelegramSessionService", _StubService,
    )

    from src.gui.views.config_view import _AddAccountDialog
    from PySide6.QtWidgets import QDialogButtonBox
    dlg = _AddAccountDialog()
    qtbot.addWidget(dlg)
    dlg.show()  # setRowVisible only reflects in widget.isVisible() once shown
    qapp.processEvents()
    assert dlg._name.isEnabled()
    assert dlg._phone.isEnabled()
    # Code + 2FA rows are HIDDEN until Telegram asks for them.
    assert not dlg._code.isVisible()
    assert not dlg._password.isVisible()
    ok_btn = dlg._btns.button(QDialogButtonBox.StandardButton.Ok)
    assert not ok_btn.isEnabled()
    dlg.close()


def test_dialog_reveals_code_row_when_code_sent(
    qapp, qtbot, monkeypatch, tmp_path: Path,
):
    """`_on_code_sent` reveals the Code row + leaves 2FA hidden."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    from src.gui.services import telegram_session

    class _StubService:
        def __init__(self, parent=None):
            from PySide6.QtCore import QObject, Signal
            class _S(QObject):
                connected = Signal(bool); code_sent = Signal(str)
                code_delivery = Signal(object)
                signed_in = Signal(); password_required = Signal()
                session_snapshot = Signal(str); me_ready = Signal(object)
                error = Signal(str, str)
            self._s = _S()
            for sig in ("connected", "code_sent", "code_delivery", "signed_in",
                        "password_required", "session_snapshot",
                        "me_ready", "error"):
                setattr(self, sig, getattr(self._s, sig))
        def start_thread(self): pass
        def stop_thread(self): pass

    monkeypatch.setattr(
        telegram_session, "TelegramSessionService", _StubService,
    )

    from src.gui.views.config_view import _AddAccountDialog
    dlg = _AddAccountDialog()
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()
    assert not dlg._code.isVisible()

    dlg._on_code_sent("hash_abc123")
    qapp.processEvents()
    assert dlg._code.isVisible()
    assert dlg._code.isEnabled()
    # 2FA still hidden — Telegram hasn't asked yet.
    assert not dlg._password.isVisible()
    dlg.close()


def test_dialog_reveals_password_row_when_required(
    qapp, qtbot, monkeypatch, tmp_path: Path,
):
    """`_on_password_required` reveals the 2FA password row."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    from src.gui.services import telegram_session

    class _StubService:
        def __init__(self, parent=None):
            from PySide6.QtCore import QObject, Signal
            class _S(QObject):
                connected = Signal(bool); code_sent = Signal(str)
                code_delivery = Signal(object)
                signed_in = Signal(); password_required = Signal()
                session_snapshot = Signal(str); me_ready = Signal(object)
                error = Signal(str, str)
            self._s = _S()
            for sig in ("connected", "code_sent", "code_delivery", "signed_in",
                        "password_required", "session_snapshot",
                        "me_ready", "error"):
                setattr(self, sig, getattr(self._s, sig))
        def start_thread(self): pass
        def stop_thread(self): pass

    monkeypatch.setattr(
        telegram_session, "TelegramSessionService", _StubService,
    )

    from src.gui.views.config_view import _AddAccountDialog
    dlg = _AddAccountDialog()
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()
    assert not dlg._password.isVisible()

    dlg._on_password_required()
    qapp.processEvents()
    assert dlg._password.isVisible()
    assert dlg._password.isEnabled()
    dlg.close()


def test_dialog_apply_stores_session_in_control_store_and_appends_account(
    qapp, qtbot, monkeypatch, tmp_path: Path,
):
    """Simulate a successful sign-in by directly setting the dialog's
    captured blob; apply() must put the session into the control store
    (never a loose sidecar file) + return a AppConfig with the new
    Account."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    # Stub the service so dialog construction doesn't start a real thread.
    from src.gui.services import telegram_session

    class _StubService:
        def __init__(self, parent=None):
            from PySide6.QtCore import QObject, Signal
            class _S(QObject):
                connected = Signal(bool); code_sent = Signal(str)
                code_delivery = Signal(object)
                signed_in = Signal(); password_required = Signal()
                session_snapshot = Signal(str); me_ready = Signal(object)
                error = Signal(str, str)
            self._s = _S()
            for sig in ("connected", "code_sent", "code_delivery", "signed_in",
                        "password_required", "session_snapshot",
                        "me_ready", "error"):
                setattr(self, sig, getattr(self._s, sig))
        def start_thread(self): pass
        def stop_thread(self): pass

    monkeypatch.setattr(
        telegram_session, "TelegramSessionService", _StubService,
    )

    from src.gui.views.config_view import _AddAccountDialog
    dlg = _AddAccountDialog()
    qtbot.addWidget(dlg)
    qapp.processEvents()
    dlg._name.setText("Primary")
    dlg._phone.setText("+14155551234")
    dlg._api_id.setText("12345")
    dlg._api_hash.setText("0123456789abcdef0123456789abcdef")
    dlg._session_blob = "STUB_BLOB_FROM_TELETHON"
    # Telegram reports who signed in; the dialog keeps their user id so it
    # can become the default bot owner.
    dlg._on_me(type("Me", (), {"id": 777000111, "first_name": "Pat",
                               "last_name": "", "username": "pat"})())

    new_cfg = dlg.apply(AppConfig())

    # Account row appended.
    assert len(new_cfg.accounts) == 1
    acc = new_cfg.accounts[0]
    assert acc.name == "Primary"
    assert acc.tg_user_id == 777000111
    assert acc.phone == "+14155551234"
    # The session is retrievable for the account (what the listener does)...
    from src import account_secrets
    assert acc.session_path == ""
    assert account_secrets.get_session(acc) == "STUB_BLOB_FROM_TELETHON"
    assert account_secrets.get_api_creds(acc.id) == (
        12345, "0123456789abcdef0123456789abcdef",
    )
    # ...and control.db is its only home: no sidecar files, and nothing in
    # the JSON export.
    root = tmp_path / "appdata" / "CopyTrades"
    assert not (root / "accounts").exists()
    elsewhere = b"".join(
        f.read_bytes() for f in root.rglob("*")
        if f.is_file() and f.name != "control.db"
    )
    assert b"STUB_BLOB_FROM_TELETHON" not in elsewhere
    assert b"0123456789abcdef0123456789abcdef" not in elsewhere

    dlg.close()


def test_dialog_apply_raises_when_session_not_captured(
    qapp, qtbot, monkeypatch, tmp_path: Path,
):
    """If the operator clicks OK before signing in (shouldn't be possible
    — OK is disabled — but defensive guard anyway), apply raises."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    from src.gui.services import telegram_session

    class _StubService:
        def __init__(self, parent=None):
            from PySide6.QtCore import QObject, Signal
            class _S(QObject):
                connected = Signal(bool); code_sent = Signal(str)
                code_delivery = Signal(object)
                signed_in = Signal(); password_required = Signal()
                session_snapshot = Signal(str); me_ready = Signal(object)
                error = Signal(str, str)
            self._s = _S()
            for sig in ("connected", "code_sent", "code_delivery", "signed_in",
                        "password_required", "session_snapshot",
                        "me_ready", "error"):
                setattr(self, sig, getattr(self._s, sig))
        def start_thread(self): pass
        def stop_thread(self): pass

    monkeypatch.setattr(
        telegram_session, "TelegramSessionService", _StubService,
    )
    from src.gui.views.config_view import _AddAccountDialog
    import pytest
    dlg = _AddAccountDialog()
    qtbot.addWidget(dlg)
    qapp.processEvents()
    dlg._name.setText("Primary")
    with pytest.raises(ValueError, match="did not complete"):
        dlg.apply(AppConfig())
    dlg.close()


def _install_stub_service(monkeypatch):
    """Stub TelegramSessionService that records calls (no Telethon thread)."""
    from src.gui.services import telegram_session

    class _StubService:
        def __init__(self, parent=None):
            from PySide6.QtCore import QObject, Signal
            class _S(QObject):
                connected = Signal(bool); code_sent = Signal(str)
                code_delivery = Signal(object)
                signed_in = Signal(); password_required = Signal()
                session_snapshot = Signal(str); me_ready = Signal(object)
                error = Signal(str, str)
            self._s = _S()
            for sig in ("connected", "code_sent", "code_delivery", "signed_in",
                        "password_required", "session_snapshot",
                        "me_ready", "error"):
                setattr(self, sig, getattr(self._s, sig))
            self.calls: list = []
        def start_thread(self): pass
        def stop_thread(self): pass
        def resend_code(self, phone): self.calls.append(("resend_code", phone))

    monkeypatch.setattr(
        telegram_session, "TelegramSessionService", _StubService,
    )


def test_dialog_says_where_code_went_and_offers_sms_resend(
    qapp, qtbot, monkeypatch, tmp_path: Path,
):
    """An in-app delivery must be spelled out (operators wait for an SMS and
    conclude "no code was sent"), with a Resend button for the SMS fallback."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    _install_stub_service(monkeypatch)
    from telethon.tl import types
    from src.gui.services.telegram_session import describe_sent_code
    from src.gui.views.config_view import _AddAccountDialog

    dlg = _AddAccountDialog()
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()
    assert not dlg._resend_btn.isVisible()
    dlg._phone.setText("+14155551234")

    sent = types.auth.SentCode(
        type=types.auth.SentCodeTypeApp(length=5),
        phone_code_hash="hash_1",
        next_type=types.auth.CodeTypeSms(),
        timeout=120,
    )
    # Service emits delivery first, then code_sent.
    dlg._service.code_delivery.emit(describe_sent_code(sent))
    dlg._service.code_sent.emit("hash_1")
    qapp.processEvents()

    status = dlg._status.text()
    assert "not by SMS" in status
    assert "Resend via SMS" in status
    assert dlg._resend_btn.isVisible() and dlg._resend_btn.isEnabled()
    assert dlg._resend_btn.text() == "Resend via SMS"

    dlg._resend_btn.click()
    assert dlg._service.calls == [("resend_code", "+14155551234")]
    assert not dlg._resend_btn.isEnabled()  # no double-fire while in flight

    # Resend lands as SMS with no further fallback → new hash, Resend off.
    resent = types.auth.SentCode(
        type=types.auth.SentCodeTypeSms(length=5),
        phone_code_hash="hash_2", next_type=None, timeout=None,
    )
    dlg._service.code_delivery.emit(describe_sent_code(resent))
    dlg._service.code_sent.emit("hash_2")
    qapp.processEvents()
    assert dlg._phone_code_hash == "hash_2"
    assert "by SMS" in dlg._status.text()
    assert not dlg._resend_btn.isEnabled()
    dlg.close()


def test_dialog_resend_reenabled_after_error_unless_unavailable(
    qapp, qtbot, monkeypatch, tmp_path: Path,
):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    _install_stub_service(monkeypatch)
    from src.gui.services.telegram_session import CodeDelivery
    from src.gui.views.config_view import _AddAccountDialog

    dlg = _AddAccountDialog()
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()
    dlg._on_code_delivery(CodeDelivery("app", "to your Telegram app", "SMS", 60))
    dlg._on_code_sent("hash_1")

    dlg._on_resend()
    dlg._on_error("flood", "Telegram is rate-limiting. Wait 30s and try again.")
    assert dlg._resend_btn.isEnabled()  # transient → operator may retry

    dlg._on_resend()
    dlg._on_error("resend_unavailable", "no other way")
    assert not dlg._resend_btn.isEnabled()  # Telegram has no fallback left
    dlg.close()


def test_describe_sent_code_channels():
    from telethon.tl import types
    from src.gui.services.telegram_session import describe_sent_code

    def sent(t, nxt=None, timeout=None):
        return types.auth.SentCode(
            type=t, phone_code_hash="h", next_type=nxt, timeout=timeout,
        )

    app = describe_sent_code(
        sent(types.auth.SentCodeTypeApp(length=5), types.auth.CodeTypeSms(), 60)
    )
    assert (app.channel, app.next_label, app.timeout) == ("app", "SMS", 60)

    sms = describe_sent_code(sent(types.auth.SentCodeTypeSms(length=5)))
    assert (sms.channel, sms.next_label, sms.timeout) == ("sms", "", 0)

    email = describe_sent_code(sent(
        types.auth.SentCodeTypeEmailCode(email_pattern="m***@g***.com", length=6)
    ))
    assert email.channel == "email" and "m***@g***.com" in email.summary

    setup = describe_sent_code(sent(types.auth.SentCodeTypeSetUpEmailRequired()))
    assert setup.channel == "email_setup"

    class _FutureType:  # a type from a newer layer this app doesn't know
        pass
    unknown = describe_sent_code(sent(_FutureType()))
    assert unknown.channel == "unknown" and "_FutureType" in unknown.summary


def test_sign_in_again_replaces_login_and_keeps_channels(
    qapp, qtbot, monkeypatch, tmp_path: Path,
):
    """Same account id, new session — nothing cascades away, and the broken
    stored login is overwritten rather than reused."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    _install_stub_service(monkeypatch)
    from src import account_secrets
    from src.gui.views.config_view import _AddAccountDialog

    cfg = app_config.with_account_added(
        AppConfig(), account_id="acc_primary", name="Primary",
        phone="+14155551234", api_id=111, api_hash="not-a-hash",
        tg_user_id=7,
    )
    cfg = replace(cfg, channels=(app_config.Channel(
        id="ch_gold", name="Gold", account_id="acc_primary",
        chat_id=-100, profile_id="prof_gold",
    ),))
    account_secrets.set_session("acc_primary", "garbage")
    account_secrets.set_api_creds("acc_primary", 111, "not-a-hash")

    dlg = _AddAccountDialog(existing=cfg.account("acc_primary"))
    qtbot.addWidget(dlg)
    assert dlg._name.text() == "Primary" and dlg._name.isReadOnly()
    assert dlg._phone.text() == "+14155551234"
    assert dlg._api_id.text() == "111"
    assert dlg._api_hash.text() == ""  # damaged value → retype

    new_hash = "0123456789abcdef0123456789abcdef"
    dlg._api_hash.setText(new_hash)
    dlg._on_snapshot("1newsession")
    out = dlg.apply(cfg)
    dlg.close()

    assert [a.id for a in out.accounts] == ["acc_primary"]
    assert out.channels == cfg.channels
    account = out.account("acc_primary")
    assert account.api_hash == new_hash
    assert account.tg_user_id == 7  # unknown this time → kept
    assert account_secrets.get_session_by_id("acc_primary") == "1newsession"
    assert account_secrets.get_api_creds("acc_primary") == (111, new_hash)
