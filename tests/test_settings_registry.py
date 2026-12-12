"""Drift guards for the settings registry.

``src/settings_registry.py`` is the one place a setting is declared. These
tests fail when something starts using a setting that isn't declared
there, or declares it inconsistently — the drift that previously left 16
seeded settings with no Tuning field and three key lists out of step.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from src import config, db_settings, settings_registry
from src.settings_registry import BY_KEY, SETTINGS

SRC = Path(__file__).resolve().parent.parent / "src"


def test_keys_unique_and_well_formed():
    assert len(BY_KEY) == len(SETTINGS)
    for s in SETTINGS:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", s.key), s.key
        assert s.kind in ("str", "int", "float", "bool"), s.key


def test_defaults_parse_as_their_declared_kind():
    for s in SETTINGS:
        if s.default in (None, ""):
            continue
        if s.kind == "int":
            int(s.default)
        elif s.kind == "float":
            float(s.default)
        elif s.kind == "bool":
            assert s.default in ("0", "1"), s.key


def test_secrets_are_strings_without_a_seeded_default():
    for s in SETTINGS:
        if s.secret:
            assert s.kind == "str", s.key
            assert s.default is None, f"{s.key}: a secret must never be seeded"


def test_critical_settings_have_no_default():
    # A critical key with a default could never be reported missing.
    for s in SETTINGS:
        if s.critical:
            assert s.default is None, s.key


def test_runtime_state_is_not_exposed_as_config():
    for s in settings_registry.by_scope("runtime"):
        assert s.attr is None and not s.secret and not s.critical, s.key


def test_config_attrs_unique_and_upper_case():
    attrs = [s.attr for s in SETTINGS if s.attr]
    assert len(attrs) == len(set(attrs))
    for a in attrs:
        assert a == a.upper(), a


def test_derived_structures_come_from_the_registry():
    assert db_settings.DEFAULT_SETTINGS == settings_registry.defaults()
    assert db_settings.SECRET_KEYS == settings_registry.secret_keys()
    assert db_settings.CRITICAL_KEYS == settings_registry.critical_keys()
    assert config._LAZY == settings_registry.config_attrs()


def test_critical_keys_keep_operator_facing_order():
    assert db_settings.CRITICAL_KEYS == (
        "tg_phone", "tg_watched_chat_id", "tg_bot_token",
    )


_CALL = re.compile(
    r'db_settings\.(get|set)_(str|int|float|bool)\(\s*[^,()]+,\s*"([a-z0-9_]+)"'
)


def test_every_literal_db_settings_key_is_registered():
    """Any ``db_settings.get_x(path, "key")`` in src must name a declared
    setting — otherwise it has no documented type, default or scope."""
    unknown: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for m in _CALL.finditer(text):
            if m.group(3) not in BY_KEY:
                unknown.append(f"{path.relative_to(SRC)}: {m.group(3)}")
    assert not unknown, (
        "settings used but not declared in src/settings_registry.py:\n  "
        + "\n  ".join(unknown)
    )


def test_tuning_tab_fields_match_the_registry():
    """Every Tuning field must be a declared, operator-editable setting whose
    widget kind agrees with the registry's type and secrecy."""
    pytest.importorskip("PySide6")
    from src.gui.views.settings_view import _TUNING_SECTIONS

    problems: list[str] = []
    seen: set[str] = set()
    for _title, fields in _TUNING_SECTIONS:
        for f in fields:
            if f.key in seen:
                problems.append(f"{f.key}: appears twice in the Tuning tab")
            seen.add(f.key)
            s = BY_KEY.get(f.key)
            if s is None:
                problems.append(f"{f.key}: not in the registry")
                continue
            if s.scope == "runtime":
                problems.append(f"{f.key}: runtime state must not be editable")
            if (f.kind == "secret") != s.secret:
                problems.append(
                    f"{f.key}: Tuning kind={f.kind!r} but registry secret={s.secret}"
                )
            expected = {"secret": "str", "choice": "str", "text": "str"}.get(
                f.kind, f.kind
            )
            if expected != s.kind:
                problems.append(
                    f"{f.key}: Tuning kind={f.kind!r} but registry kind={s.kind!r}"
                )
    assert not problems, "\n".join(problems)
