"""Tests for the v2 config schema.

See ``docs/plans/2026-05-23-multi-channel-routing.md`` for the architectural
context. Step 1 acceptance criteria:

  - v2 round-trip: load → save → diff is empty
  - stack_registry.discover_stacks() reads v2 and emits synthetic Stack
    objects (one per Destination with an enabled route)
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src import app_config
from src.app_config import (
    Account,
    Bot,
    BotBinding,
    Channel,
    AppConfig,
    Destination,
    Profile,
    Route,
)


# ---- Helpers ---------------------------------------------------------------


def _make_stack_db(path: Path, *, tg_settings: dict[str, str]) -> None:
    """Create a minimal per-stack SQLite DB with a settings table."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        for k, v in tg_settings.items():
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (k, v))
        conn.commit()
    finally:
        conn.close()


def _sample_config() -> AppConfig:
    return AppConfig(
        accounts=(
            Account(id="acc_primary", name="Primary", phone="+9611234567",
                    session_path="C:/sessions/primary.session",
                    service_name="CT-Listener-acc_primary"),
        ),
        profiles=(
            Profile(id="prof_fe", name="Forex Engineer",
                    path="C:/profiles/fe.json", language="ar", symbol="XAUUSD"),
        ),
        channels=(
            Channel(id="ch_fe", name="Forex Engineer",
                    account_id="acc_primary", chat_id=-1001234567890,
                    profile_id="prof_fe"),
        ),
        destinations=(
            Destination(id="dest_fe", name="Forex Engineer",
                        db_path="C:/dbs/fe/copytrades.db",
                        api_host="127.0.0.1", api_port=8765,
                        service_name="CT-Api-fe"),
        ),
        bots=(
            Bot(id="bot_fe", name="FE Bot",
                token_setting_key="tg_bot_token",
                service_name="CT-Bot-fe"),
        ),
        routes=(
            Route(id="route_fe", channel_id="ch_fe",
                  destination_id="dest_fe"),
        ),
        bot_bindings=(
            BotBinding(id="bind_fe", bot_id="bot_fe",
                       scope="destination", destination_id="dest_fe"),
        ),
    )


# ---- v2 schema -------------------------------------------------------------


def test_round_trip_preserves_config(tmp_path: Path) -> None:
    original = _sample_config()
    cfg_path = tmp_path / "stacks_config.json"
    app_config.save_app_config(original, cfg_path)
    loaded = app_config.load_app_config(cfg_path)
    assert loaded == original


def test_save_writes_version_field(tmp_path: Path) -> None:
    cfg_path = tmp_path / "stacks_config.json"
    app_config.save_app_config(_sample_config(), cfg_path)
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["version"] == 2


def test_has_app_config_true_for_versioned_file(tmp_path: Path) -> None:
    cfg_path = tmp_path / "stacks_config.json"
    app_config.save_app_config(_sample_config(), cfg_path)
    assert app_config.has_app_config(cfg_path) is True


def test_has_app_config_false_for_v1_file(tmp_path: Path) -> None:
    cfg_path = tmp_path / "stacks_config.json"
    cfg_path.write_text(json.dumps({"stacks": []}), encoding="utf-8")
    assert app_config.has_app_config(cfg_path) is False


def test_has_app_config_false_for_missing_file(tmp_path: Path) -> None:
    assert app_config.has_app_config(tmp_path / "missing.json") is False


def test_load_app_config_returns_none_for_v1(tmp_path: Path) -> None:
    cfg_path = tmp_path / "stacks_config.json"
    cfg_path.write_text(json.dumps({"stacks": []}), encoding="utf-8")
    assert app_config.load_app_config(cfg_path) is None


# ---- Account.phone_display (Day-4 PII redaction) --------------------------


def test_phone_display_redacts_middle_digits():
    a = Account(id="x", name="x", phone="+9611234567",
                session_path="", service_name="")
    assert a.phone_display() == "+961***4567"


def test_phone_display_handles_us_format():
    a = Account(id="x", name="x", phone="+15551234567",
                session_path="", service_name="")
    assert a.phone_display() == "+155***4567"


def test_phone_display_returns_unset_when_empty():
    a = Account(id="x", name="x", phone="",
                session_path="", service_name="")
    assert a.phone_display() == "<unset>"


def test_phone_display_returns_unset_when_whitespace():
    a = Account(id="x", name="x", phone="   ",
                session_path="", service_name="")
    assert a.phone_display() == "<unset>"


def test_phone_display_does_not_mangle_short_phones():
    """Phones with ≤6 digits return as-is; redaction would obscure too much."""
    a = Account(id="x", name="x", phone="+12345",
                session_path="", service_name="")
    assert a.phone_display() == "+12345"


def test_phone_display_redact_false_returns_raw():
    """For Telethon auth and similar callsites that need the real value."""
    a = Account(id="x", name="x", phone="+9611234567",
                session_path="", service_name="")
    assert a.phone_display(redact=False) == "+9611234567"


def test_phone_display_handles_spaces_in_phone():
    """Phone with separators (operator-entered): output is canonicalized.

    Cut is at the boundary AFTER the 3rd digit, dropping any separator
    that came right after. So `+961 12 34 56 78` → `+961***5678`.
    """
    a = Account(id="x", name="x", phone="+961 12 34 56 78",
                session_path="", service_name="")
    assert a.phone_display() == "+961***5678"


def test_lookup_helpers(tmp_path: Path) -> None:
    cfg = _sample_config()
    assert cfg.account("acc_primary").phone == "+9611234567"
    assert cfg.channel("ch_fe").chat_id == -1001234567890
    assert cfg.channel_by_chat_id(-1001234567890).id == "ch_fe"
    assert cfg.channel_by_chat_id(999) is None
    assert cfg.routes_for_channel("ch_fe") == (cfg.routes[0],)
    assert cfg.routes_for_destination("dest_fe") == (cfg.routes[0],)
    assert cfg.bindings_for_destination("dest_fe") == (cfg.bot_bindings[0],)


def test_binding_global_scope_matches_every_destination() -> None:
    cfg = AppConfig(
        destinations=(
            Destination(id="d1", name="d1", db_path="", api_host="", api_port=0, service_name=""),
            Destination(id="d2", name="d2", db_path="", api_host="", api_port=0, service_name=""),
        ),
        bot_bindings=(BotBinding(id="b", bot_id="bot_global", scope="global"),),
    )
    assert cfg.bindings_for_destination("d1") == cfg.bot_bindings
    assert cfg.bindings_for_destination("d2") == cfg.bot_bindings


def test_binding_validation_requires_target_for_scope() -> None:
    with pytest.raises(ValueError, match="destination"):
        BotBinding(id="b", bot_id="bot", scope="destination")
    with pytest.raises(ValueError, match="channel"):
        BotBinding(id="b", bot_id="bot", scope="channel")
    with pytest.raises(ValueError, match="route"):
        BotBinding(id="b", bot_id="bot", scope="route")
    with pytest.raises(ValueError, match="must be one of"):
        BotBinding(id="b", bot_id="bot", scope="bogus")  # type: ignore[arg-type]


def test_binding_global_scope_has_no_target_requirement() -> None:
    # Should not raise.
    BotBinding(id="b", bot_id="bot", scope="global")


def test_binding_serialization_omits_none_targets(tmp_path: Path) -> None:
    cfg = AppConfig(
        bot_bindings=(BotBinding(id="b", bot_id="bot", scope="global"),),
    )
    cfg_path = tmp_path / "c.json"
    app_config.save_app_config(cfg, cfg_path)
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    binding = data["bot_bindings"][0]
    assert "destination_id" not in binding
    assert "channel_id" not in binding
    assert "route_id" not in binding


def test_stack_registry_reads_config_directly(tmp_path: Path, monkeypatch) -> None:
    """discover_stacks() on an already-v2 file derives synthetic Stacks
    without re-running migration."""
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("APPDATA", str(appdata))

    db_path = appdata / "CopyTrades" / "dest_a" / "copytrades.db"
    _make_stack_db(db_path, tg_settings={
        "api_host": "127.0.0.1",
        "api_port": "8765",
    })
    cfg_path = appdata / "CopyTrades" / "stacks_config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    config = AppConfig(
        accounts=(Account(id="acc_x", name="A", phone="+961X",
                          session_path="", service_name="CT-Listener-acc_x"),),
        profiles=(Profile(id="prof_a", name="A", path=""),),
        channels=(Channel(id="ch_a", name="A", account_id="acc_x",
                          chat_id=-1, profile_id="prof_a"),),
        destinations=(Destination(id="dest_a", name="Dest A",
                                  db_path=str(db_path), api_host="",
                                  api_port=0, service_name="CT-Api-A"),),
        bots=(Bot(id="bot_a", name="Bot A", token_setting_key="tg_bot_token",
                  service_name="CT-Bot-A"),),
        routes=(Route(id="r_a", channel_id="ch_a", destination_id="dest_a"),),
        bot_bindings=(BotBinding(id="bind_a", bot_id="bot_a", scope="destination",
                                 destination_id="dest_a"),),
    )
    app_config.save_app_config(config, cfg_path)

    import importlib

    from src.gui.services import stack_registry
    importlib.reload(stack_registry)
    stacks = stack_registry.discover_stacks()

    assert len(stacks) == 1
    s = stacks[0]
    assert s.name == "Dest A"
    assert s.service_names == ("CT-Api-A", "CT-Bot-A", "CT-Listener-acc_x")


def test_stack_registry_skips_disabled_routes(tmp_path: Path, monkeypatch) -> None:
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("APPDATA", str(appdata))
    cfg_path = appdata / "CopyTrades" / "stacks_config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    config = AppConfig(
        accounts=(Account(id="a", name="a", phone="", session_path="", service_name="s"),),
        profiles=(Profile(id="p", name="p", path=""),),
        channels=(Channel(id="c", name="c", account_id="a", chat_id=1, profile_id="p"),),
        destinations=(Destination(id="d", name="D", db_path="",
                                  api_host="", api_port=0, service_name="CT-Api-D"),),
        bots=(),
        routes=(Route(id="r", channel_id="c", destination_id="d", enabled=False),),
        bot_bindings=(),
    )
    app_config.save_app_config(config, cfg_path)
    import importlib

    from src.gui.services import stack_registry
    importlib.reload(stack_registry)
    assert stack_registry.discover_stacks() == []
