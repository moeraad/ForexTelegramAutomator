"""Load/save channel JSON with structured triggers round-trip.

Profiles may or may not have a ``triggers`` field. When present, the
derived prompt fields (vocabulary_table, worked_examples,
triage_keep_triggers, commentary_filter) are recomputed on save so the
JSON stays internally consistent. When absent, triggers are inferred
from the legacy fields so the Triggers tab is never empty on a
populated profile.
"""
from __future__ import annotations

import json
import re
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path

from src.config import BASE_DIR
from src.profile_render import render_prompt_fields


_BRACKET_TYPE_RE = re.compile(r"^\[([A-Z_]+)\]\s*$")
_BULLET_RE = re.compile(r"^[-•·]\s*(.+)$")
_EXAMPLE_RE = re.compile(
    r"Ex\d+\s*\(([A-Z_]+)\)\s*:\s*\"(.*?)\"\s*->",
    re.DOTALL,
)


_FIELD_ORDER = (
    "name",
    "description",
    "symbol",
    "language",
    "shorthand_decode_example",
    "header",
    "vocabulary_table",
    "compound_messages",
    "commentary_filter",
    "directional_command_flow",
    "worked_examples",
    "triage_keep_triggers",
    "triggers",
)


def _configured_profile_path(name: str) -> Path | None:
    """The file the config records for the profile called ``name``, or
    None when the config has no such profile.

    A recorded path that no longer exists (config carried over from
    another install) falls back to a same-named file in the places
    profiles are kept; failing that the recorded path is returned as-is,
    so callers report and create the file where the config points.
    """
    try:
        from src import app_config
        cfg = app_config.load_app_config(app_config.config_path())
    except Exception:  # noqa: BLE001 - unreadable config = no config
        return None
    if cfg is None:
        return None
    for prof in cfg.profiles:
        if prof.name != name or not prof.path:
            continue
        recorded = Path(prof.path)
        if recorded.exists():
            return recorded
        from src.gui.services.stack_registry import profiles_dir
        for candidate in (profiles_dir() / recorded.name,
                          BASE_DIR / "channels" / recorded.name):
            if candidate.exists():
                return candidate
        return recorded
    return None


def profile_path(stack_name: str) -> Path:
    """Resolve a profile's JSON path. Every load AND save goes through
    here, so the editor always writes the file it read.

    Priority:
      1. The path the config records for a Profile with this name.
      2. %APPDATA%/CopyTrades/<stack>/profile.json.
      3. The legacy <project>/channels/<stack>.json if it exists there
         but not under APPDATA.
    """
    configured = _configured_profile_path(stack_name)
    if configured is not None:
        return configured
    from src.gui.services.stack_registry import _default_profile_path
    appdata_path = _default_profile_path(stack_name)
    legacy_path = BASE_DIR / "channels" / f"{stack_name}.json"
    if appdata_path.exists():
        return appdata_path
    if legacy_path.exists():
        return legacy_path
    return appdata_path  # nothing exists yet; new writes go to APPDATA


def _save_target(stack_name: str, source: Path) -> Path:
    """Where to write the profile read from ``source``: a configured profile
    always goes inside the data folder, the only place backups include and
    upgrades keep."""
    from src import app_config
    from src.gui.services.stack_registry import profiles_dir

    root = app_config.config_path().parent.resolve()
    if source.resolve().is_relative_to(root):
        return source
    cfg = app_config.load_app_config(app_config.config_path())
    profile = next(
        (p for p in cfg.profiles if p.name == stack_name and p.path), None,
    ) if cfg is not None else None
    if profile is None:
        return source  # a file the config does not list stays where it is
    target = profiles_dir() / source.name
    # Never take over a file that belongs to a different profile.
    if any(p.id != profile.id and p.path and Path(p.path) == target
           for p in cfg.profiles):
        target = profiles_dir() / f"{profile.id}.json"
    return target


def _record_profile_path(stack_name: str, target: Path) -> None:
    """Point the config at ``target``, so every reader follows the move."""
    from src import app_config

    cfg = app_config.load_app_config(app_config.config_path())
    if cfg is None:
        return
    profile = next(
        (p for p in cfg.profiles if p.name == stack_name and p.path), None,
    )
    if profile is None or Path(profile.path) == target:
        return
    app_config.save_app_config(replace(cfg, profiles=tuple(
        replace(p, path=str(target)) if p.id == profile.id else p
        for p in cfg.profiles
    )))


def load_profile(stack_name: str) -> OrderedDict:
    p = profile_path(stack_name)
    if not p.exists():
        return OrderedDict()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return OrderedDict()
    _migrate_reply_intent_keys(data)
    return OrderedDict(data)


def _migrate_reply_intent_keys(data: dict) -> None:
    """Convert legacy ``reply_intent_activate`` / ``reply_intent_ignore``
    phrase lists into ``triggers`` rows with action_types
    TRIGGER_PARENT / IGNORE_PARENT.

    Earlier versions stored reply intents as separate top-level lists.
    The 2026-05-26 refactor folded them into the unified triggers
    array so they reuse the full editing experience (samples, context
    tokens, Test pane). Migration is one-shot, idempotent, and
    in-place: legacy keys are removed; rebuilt rows are appended to
    ``triggers``. Re-save persists the migrated shape.
    """
    legacy_activate = data.pop("reply_intent_activate", None)
    legacy_ignore = data.pop("reply_intent_ignore", None)
    if not (isinstance(legacy_activate, list) or isinstance(legacy_ignore, list)):
        return
    triggers = data.get("triggers")
    if not isinstance(triggers, list):
        triggers = []
        data["triggers"] = triggers
    existing_phrases: set[tuple[str, str]] = {
        ((t.get("action_type") or "").upper(), (t.get("phrase") or "").strip())
        for t in triggers
        if isinstance(t, dict)
    }
    for action_type, raw in (
        ("TRIGGER_PARENT", legacy_activate),
        ("IGNORE_PARENT", legacy_ignore),
    ):
        if not isinstance(raw, list):
            continue
        for phrase in raw:
            if not isinstance(phrase, str):
                continue
            phrase = phrase.strip()
            if not phrase:
                continue
            key = (action_type, phrase)
            if key in existing_phrases:
                continue
            triggers.append({
                "phrase": phrase,
                "action_type": action_type,
                "samples": [phrase],
                "context_tokens": [],
            })
            existing_phrases.add(key)


def save_profile(stack_name: str, data: dict) -> Path:
    """Atomic-ish write with .bak backup. Re-renders derived fields if triggers present."""
    source = profile_path(stack_name)
    p = _save_target(stack_name, source)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        try:
            p.with_suffix(".json.bak").write_bytes(p.read_bytes())
        except OSError:
            pass

    triggers = data.get("triggers")
    if isinstance(triggers, list) and triggers:
        rendered = render_prompt_fields(triggers)
        for k, v in rendered.items():
            data[k] = v

    ordered = OrderedDict()
    for key in _FIELD_ORDER:
        if key in data:
            ordered[key] = data[key]
    for key, value in data.items():
        if key not in ordered:
            ordered[key] = value

    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ordered, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)
    if p != source:
        _record_profile_path(stack_name, p)
    return p


def normalize_triggers(raw) -> list[dict]:
    """Coerce loaded JSON 'triggers' into a clean list of dicts.

    Accepts both the legacy `action_type: "..."` shape AND the newer
    compound `action_types: [...]` shape the Profile Generator wizard
    writes. Compound entries are fanned out into one normalised dict
    per bucket so the Triggers editor (which groups by a single
    `action_type`) can render them correctly. `context_tokens` and
    `pending` are preserved when present — both feed the trigger
    matcher's Layer-1 logic.
    """
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        # Compound shape (`action_types: [...]`) takes precedence; fall
        # back to legacy singular `action_type`. This is the schema
        # mismatch that caused wizard-saved triggers to load as empty.
        ats_raw = entry.get("action_types")
        if isinstance(ats_raw, list) and ats_raw:
            action_types = [str(a).strip().upper() for a in ats_raw if str(a).strip()]
        else:
            single = str(entry.get("action_type") or "").strip().upper()
            action_types = [single] if single else []
        if not action_types:
            continue
        phrase = str(entry.get("phrase") or "").strip()
        samples_raw = entry.get("samples") or []
        if isinstance(samples_raw, str):
            samples = [samples_raw]
        elif isinstance(samples_raw, list):
            samples = [str(s) for s in samples_raw if str(s).strip()]
        else:
            samples = []
        note = str(entry.get("note") or "").strip()
        # context_tokens feeds the trigger matcher's Layer-1 AND-gate
        # — preserve as a list of strings. Drop non-list / non-string
        # values silently rather than failing the whole load.
        ctx_raw = entry.get("context_tokens") or []
        if isinstance(ctx_raw, list):
            context_tokens = [str(c).strip() for c in ctx_raw if str(c).strip()]
        else:
            context_tokens = []
        # pending is meaningful only for OPEN triggers; carry through
        # unchanged so the editor and matcher see the same value.
        pending = entry.get("pending")
        if pending is not None and not isinstance(pending, bool):
            pending = None
        enabled = entry.get("enabled")
        if not isinstance(enabled, bool):
            enabled = True
        for at in action_types:
            out.append({
                "action_type": at,
                "phrase": phrase,
                "samples": samples,
                "note": note,
                "context_tokens": context_tokens,
                "pending": pending,
                "enabled": enabled,
            })
    return out


def derive_triggers_from_legacy_fields(profile: dict) -> list[dict]:
    """Build a triggers list from vocabulary_table / worked_examples /
    commentary_filter when the profile has no structured ``triggers`` array.

    Recognises the format the generator wizard emits:

        VOCABULARY -> ACTION MAP:
          [MOVE_SL_BE]
            - secure entry
            - amnk d5olk

        Ex1 (MOVE_SL_BE): "..."
          -> [{"type":"MOVE_SL_BE"}]

        COMMENTARY FILTER (do NOT act on these):
          - religious phrase
    """
    out: list[dict] = []

    vocab = str(profile.get("vocabulary_table") or "")
    current_type: str | None = None
    for line in vocab.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = _BRACKET_TYPE_RE.match(stripped)
        if m:
            current_type = m.group(1).upper()
            continue
        bm = _BULLET_RE.match(stripped)
        if bm and current_type:
            phrase = bm.group(1).strip()
            if phrase:
                out.append({
                    "action_type": current_type,
                    "phrase": phrase,
                    "samples": [],
                    "note": "from vocabulary_table",
                })

    examples = str(profile.get("worked_examples") or "")
    for at, sample in _EXAMPLE_RE.findall(examples):
        sample = sample.strip()
        if not sample:
            continue
        out.append({
            "action_type": at.upper(),
            "phrase": "",
            "samples": [sample],
            "note": "from worked_examples",
        })

    commentary = str(profile.get("commentary_filter") or "")
    for line in commentary.splitlines():
        stripped = line.strip()
        bm = _BULLET_RE.match(stripped)
        if bm:
            phrase = bm.group(1).strip()
            if phrase:
                out.append({
                    "action_type": "IGNORE",
                    "phrase": phrase,
                    "samples": [],
                    "note": "from commentary_filter",
                })

    return out


def load_triggers(profile: dict) -> list[dict]:
    """Return the triggers list for a profile, falling back to legacy parsing."""
    triggers = normalize_triggers(profile.get("triggers", []))
    if triggers:
        return triggers
    return derive_triggers_from_legacy_fields(profile)
