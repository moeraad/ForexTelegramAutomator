"""Control store (control.db): topology + encrypted Telegram secrets.

Covers the store itself, app_config on top of it, account_secrets, and
backup/restore. Real SQLite throughout — no mocks, per the
project's "don't mock the DB" rule.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src import account_secrets, app_config, control_store
from src.app_config import Account, Channel, AppConfig, Destination, Profile, Route

API_HASH = "0123456789abcdef0123456789abcdef"
SESSION = "1BVtsOHwBu5SESSIONBLOBsecretVALUEthatMustNeverBePlaintext="


@pytest.fixture
def root(tmp_path: Path, monkeypatch) -> Path:
    """An isolated CopyTrades APPDATA folder."""
    monkeypatch.setenv("APPDATA", str(tmp_path))
    r = tmp_path / "CopyTrades"
    r.mkdir()
    return r


def _cfg(session_path: str = "", api_hash: str = API_HASH) -> AppConfig:
    return AppConfig(
        accounts=(Account(id="acc_a", name="Primary", phone="+14155551234",
                          session_path=session_path, service_name="CT-Listener-acc_a",
                          api_id=12345, api_hash=api_hash),),
        profiles=(Profile(id="p1", name="Gold", path="p1.json"),),
        channels=(Channel(id="ch1", name="Gold chan", account_id="acc_a",
                          chat_id=-100123, profile_id="p1"),),
        destinations=(Destination(id="d1", name="Demo", db_path="",
                                  api_host="127.0.0.1", api_port=8765,
                                  service_name="CT-Api-d1"),),
        routes=(Route(id="r1", channel_id="ch1", destination_id="d1",
                      allowed_action_types=("OPEN",)),),
    )


def _raw(p: Path) -> bytes:
    return p.read_bytes()


# ---- control_store ---------------------------------------------------------

def test_reads_never_create_the_store(root: Path):
    assert control_store.read_config(root) is None
    assert control_store.get_secret(root, "account", "x", "session") == ""
    assert control_store.list_secret_keys(root) == []
    control_store.delete_secret(root, "account", "x", "session")
    assert not control_store.db_path(root).exists()


def test_config_document_round_trip_and_rev(root: Path):
    assert control_store.write_config(root, '{"version": 2}') == 1
    assert control_store.write_config(root, '{"version": 2, "x": 1}') == 2
    assert control_store.read_config(root) == ('{"version": 2, "x": 1}', 2)


def test_secret_round_trip(root: Path):
    control_store.set_secret(root, "account", "acc_a", "session", SESSION)
    assert control_store.get_secret(root, "account", "acc_a", "session") == SESSION
    assert control_store.list_secret_keys(root) == [("account", "acc_a", "session")]
    # Empty value deletes.
    control_store.set_secret(root, "account", "acc_a", "session", "")
    assert control_store.list_secret_keys(root) == []


def test_secrets_are_portable_plain_text(root: Path, tmp_path: Path):
    """Operator decision: secrets are NOT tied to this PC, so control.db
    copied to another machine (a backup restore) still yields them."""
    import shutil
    control_store.set_secret(root, "account", "acc_a", "session", SESSION)
    assert SESSION.encode() in _raw(control_store.db_path(root))
    other_pc = tmp_path / "other_pc" / "CopyTrades"
    other_pc.mkdir(parents=True)
    shutil.copy2(control_store.db_path(root), control_store.db_path(other_pc))
    assert control_store.get_secret(other_pc, "account", "acc_a", "session") == SESSION


def test_write_config_applies_secrets_in_the_same_transaction(root: Path):
    control_store.set_secret(root, "account", "old", "api_hash", "gone")
    control_store.write_config(
        root, "{}",
        set_secrets={("account", "acc_a", "api_hash"): API_HASH},
        delete_secrets=[("account", "old", "api_hash")],
    )
    assert control_store.list_secret_keys(root) == [("account", "acc_a", "api_hash")]


# ---- app_config on the store -------------------------------------------------

def test_no_config_until_first_save(root: Path):
    p = root / "stacks_config.json"
    assert not app_config.has_app_config(p) and app_config.load_app_config(p) is None


def test_first_run_seeds_an_empty_config_once(root: Path):
    p = root / "stacks_config.json"
    assert app_config.init_control_store(p) is True
    assert app_config.has_app_config(p) and app_config.load_app_config(p) == AppConfig()
    app_config.save_app_config(_cfg(), p)
    # Never clobbers an existing config.
    assert app_config.init_control_store(p) is False
    assert app_config.load_app_config(p) == _cfg()


def test_a_json_file_alone_is_not_a_config(root: Path):
    """stacks_config.json is an export only — it is never read back."""
    p = root / "stacks_config.json"
    p.write_text('{"version": 2, "accounts": []}', encoding="utf-8")
    assert not app_config.has_app_config(p) and app_config.load_app_config(p) is None


def test_api_hash_is_kept_out_of_the_json_export(root: Path):
    p = root / "stacks_config.json"
    app_config.save_app_config(_cfg(), p)

    assert app_config.load_app_config(p) == _cfg()  # hash re-attached for callers
    export = json.loads(p.read_text(encoding="utf-8"))
    assert export["accounts"][0]["api_hash"] == ""
    assert "control.db" in export["_note"]
    # The export stays secret-free (it is the file people open and paste
    # around); the secrets live in control.db only.
    assert API_HASH.encode() not in _raw(p)
    assert not p.with_name(p.name + ".tmp").exists()


def test_edits_to_the_export_are_ignored(root: Path):
    p = root / "stacks_config.json"
    app_config.save_app_config(_cfg(), p)
    p.write_text('{"version": 2, "accounts": []}', encoding="utf-8")
    assert app_config.load_app_config(p) == _cfg()
    p.unlink()
    assert app_config.has_app_config(p) and app_config.load_app_config(p) == _cfg()


def test_saving_an_account_without_api_hash_keeps_the_stored_one(root: Path):
    """The setup wizard builds Accounts with no api_hash; saving one must
    not wipe the hash Add Account stored."""
    p = root / "stacks_config.json"
    account_secrets.set_api_creds("acc_a", 12345, API_HASH)
    app_config.save_app_config(_cfg(api_hash=""), p)
    assert app_config.load_app_config(p).accounts[0].api_hash == API_HASH
    assert account_secrets.get_api_creds("acc_a") == (12345, API_HASH)


def test_removing_an_account_does_not_destroy_its_session(root: Path):
    """A save from a stale in-memory config must not wipe a login."""
    p = root / "stacks_config.json"
    app_config.save_app_config(_cfg(), p)
    account_secrets.set_session("acc_a", SESSION)
    app_config.save_app_config(AppConfig(), p)
    assert control_store.get_secret(root, "account", "acc_a", "session") == SESSION


# ---- account_secrets -------------------------------------------------------

def test_account_secrets_round_trip(root: Path):
    acct = _cfg().accounts[0]
    assert account_secrets.get_session(acct) == ""
    assert account_secrets.get_api_creds("acc_a") == (None, "")
    account_secrets.set_session("acc_a", SESSION)
    account_secrets.set_api_creds("acc_a", 12345, API_HASH)
    assert account_secrets.get_session(acct) == SESSION
    assert account_secrets.get_api_creds("acc_a") == (12345, API_HASH)


def test_plaintext_sidecar_files_are_not_read(root: Path):
    acc_dir = root / "accounts"
    acc_dir.mkdir()
    f = acc_dir / "acc_a.session.txt"
    f.write_text("PLAINTEXT_BLOB", encoding="utf-8")
    (acc_dir / "acc_a.creds.json").write_text(
        json.dumps({"api_id": 777, "api_hash": "h"}), encoding="utf-8")
    assert account_secrets.get_session(_cfg(session_path=str(f)).accounts[0]) == ""
    assert account_secrets.get_api_creds("acc_a") == (None, "")


def test_session_found_by_account_id_without_session_path(root: Path):
    account_secrets.set_session("acc_a", SESSION)
    assert account_secrets.get_session(_cfg(session_path="").accounts[0]) == SESSION


def test_remembered_credentials_live_in_the_control_store(root: Path):
    from src.gui.services import telegram_session as ts
    assert ts.load_remembered_credentials() == (None, "", "")
    ts.save_remembered_credentials(12345, API_HASH, "+14155551234")
    assert ts.load_remembered_credentials() == (12345, API_HASH, "+14155551234")
    assert not (root / "telegram.json").exists()


# ---- backup / restore ------------------------------------------------------

def test_backup_and_restore_carry_the_control_store(root: Path, tmp_path: Path):
    import zipfile
    from src.gui.services import backup_io
    p = root / "stacks_config.json"
    app_config.save_app_config(_cfg(), p)
    account_secrets.set_session("acc_a", SESSION)

    zip_path = backup_io.make_backup(tmp_path / "out").zip_path
    assert "control.db" in zipfile.ZipFile(zip_path).namelist()

    app_config.save_app_config(AppConfig(), p)
    account_secrets.set_session("acc_a", "")
    assert backup_io.restore_backup(zip_path).success
    acct = app_config.load_app_config(p).accounts[0]
    assert app_config.load_app_config(p) == _cfg()
    assert account_secrets.get_session(acct) == SESSION


def test_restore_rejects_a_zip_without_control_db(root: Path, tmp_path: Path):
    import zipfile
    from src.gui.services import backup_io
    z = tmp_path / "bad.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("stacks_config.json", "{}")
    res = backup_io.restore_backup(z)
    assert not res.success and "control.db" in res.error


def test_backup_includes_channel_profiles(root: Path, tmp_path: Path):
    """Profiles created in the app live in <data>/channels and must travel
    with a backup (they used to sit in the install folder and were lost on
    reinstall)."""
    import zipfile
    from src.gui.services import backup_io
    from src.gui.services.stack_registry import profiles_dir
    app_config.save_app_config(_cfg(), root / "stacks_config.json")
    d = profiles_dir()
    assert d == root / "channels"
    d.mkdir(parents=True)
    (d / "hadi.json").write_text('{"name": "Hadi"}', encoding="utf-8")
    res = backup_io.make_backup(tmp_path / "out")
    with zipfile.ZipFile(res.zip_path) as zf:
        assert "channels/hadi.json" in zf.namelist()


# ---- config paths survive a move to another Windows user / PC --------------
# Regression: a config restored for user "Administrator" still pointed the
# services at C:\Users\mraad\..., so the bot and listener read an empty DB.

def _cfg_with_paths(db_path: str, profile_path: str) -> AppConfig:
    from dataclasses import replace
    c = _cfg()
    return replace(
        c,
        destinations=(replace(c.destinations[0], db_path=db_path),) + c.destinations[1:],
        profiles=(replace(c.profiles[0], path=profile_path),) + c.profiles[1:],
    ) if c.destinations and c.profiles else c


def test_paths_inside_the_data_folder_are_stored_relative(root: Path):
    p = root / "stacks_config.json"
    db = root / "dest_a" / "copytrades.db"
    prof = root / "channels" / "hadi.json"
    cfg = _cfg_with_paths(str(db), str(prof))
    if not (cfg.destinations and cfg.profiles):
        pytest.skip("fixture config has no destination/profile")
    app_config.save_app_config(cfg, p)
    doc = json.loads(control_store.read_config(root)[0])
    assert doc["destinations"][0]["db_path"] == "%DATA%/dest_a/copytrades.db"
    assert doc["profiles"][0]["path"] == "%DATA%/channels/hadi.json"
    loaded = app_config.load_app_config(p)
    assert Path(loaded.destinations[0].db_path) == db
    assert Path(loaded.profiles[0].path) == prof


def test_config_restored_for_another_user_resolves_to_this_users_folder(
    root: Path, tmp_path: Path,
):
    import shutil
    p = root / "stacks_config.json"
    cfg = _cfg_with_paths(str(root / "dest_a" / "copytrades.db"),
                          str(root / "channels" / "hadi.json"))
    if not (cfg.destinations and cfg.profiles):
        pytest.skip("fixture config has no destination/profile")
    app_config.save_app_config(cfg, p)
    other = tmp_path / "Users" / "Administrator" / "AppData" / "Roaming" / "CopyTrades"
    other.mkdir(parents=True)
    shutil.copy2(control_store.db_path(root), control_store.db_path(other))
    loaded = app_config.load_app_config(other / "stacks_config.json")
    assert Path(loaded.destinations[0].db_path) == other / "dest_a" / "copytrades.db"
    assert Path(loaded.profiles[0].path) == other / "channels" / "hadi.json"


def test_full_path_from_another_users_data_folder_is_rebased(root: Path):
    """A config saved by an earlier build holds full paths."""
    theirs = r"C:\Users\someone\AppData\Roaming\CopyTrades\dest_a\copytrades.db"
    assert Path(app_config._path_from_portable(theirs, root)) == root / "dest_a" / "copytrades.db"
    assert app_config._path_to_portable(theirs, root) == "%DATA%/dest_a/copytrades.db"
    # A path outside any data folder is left exactly as the operator set it.
    elsewhere = r"D:\trading\copytrades.db"
    assert app_config._path_from_portable(elsewhere, root) == elsewhere
    assert app_config._path_to_portable(elsewhere, root) == elsewhere
    assert app_config._path_from_portable("", root) == ""
    # A plain relative path is not ours to reinterpret.
    assert app_config._path_from_portable("p1.json", root) == "p1.json"
    assert app_config._path_to_portable("p1.json", root) == "p1.json"


# ---- a profile recorded inside the install folder ---------------------------
# Regression: older builds wrote a profile created in the app to
# <install>/_internal/channels; an upgrade replaced that folder and the
# Profile editor showed "profile file not found: ...\_internal\channels\...".

def test_lost_install_folder_profile_resolves_to_the_data_folder(
    root: Path, tmp_path: Path,
):
    p = root / "stacks_config.json"
    gone = tmp_path / "Local" / "CopyTrades" / "_internal" / "channels" / "hadi_forex.json"
    app_config.save_app_config(_cfg_with_paths("", str(gone)), p)
    loaded = app_config.load_app_config(p)
    assert Path(loaded.profiles[0].path) == root / "channels" / "hadi_forex.json"
    # The next save stores the healed, portable path.
    app_config.save_app_config(loaded, p)
    doc = json.loads(control_store.read_config(root)[0])
    assert doc["profiles"][0]["path"] == "%DATA%/channels/hadi_forex.json"


def test_install_folder_profile_still_on_disk_is_left_alone(
    root: Path, tmp_path: Path,
):
    p = root / "stacks_config.json"
    there = tmp_path / "Local" / "CopyTrades" / "_internal" / "channels" / "x.json"
    there.parent.mkdir(parents=True)
    there.write_text("{}", encoding="utf-8")
    app_config.save_app_config(_cfg_with_paths("", str(there)), p)
    assert Path(app_config.load_app_config(p).profiles[0].path) == there
