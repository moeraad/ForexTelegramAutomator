"""Which AI models the operator can pick, fetched from the provider.

The model dropdowns used to be hardcoded lists, so a newly released model
could not be selected without a code change. This module asks each
provider for its current models (``GET /v1/models``), caches the answer on
disk, and always merges in the built-in names so the dropdowns work
offline, before a key is entered, and when a fetch fails.

Pure functions plus a small JSON cache — no Qt, no DB. The GUI calls
``refresh`` on a worker thread; nothing here runs in the trade path, and
the services never read this cache (they use whatever model name is in
settings).

A listed model is only one the provider says the key can use. It is NOT a
promise that the interpreter prompt works well on it — re-run the replay
fixtures after switching (see CLAUDE.md, "Testing notes").
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

PROVIDERS = ("openai", "anthropic")

# Known-good names, always offered. Order = the order the app recommends.
FALLBACK: dict[str, tuple[str, ...]] = {
    "openai": ("gpt-5", "gpt-5-mini", "gpt-5-nano"),
    "anthropic": (
        "claude-opus-4-7", "claude-sonnet-4-6", "claude-haiku-4-5-20251001",
    ),
}

CACHE_TTL = timedelta(hours=24)

_ENDPOINTS = {
    "openai": "https://api.openai.com/v1/models",
    "anthropic": "https://api.anthropic.com/v1/models?limit=1000",
}

# OpenAI's endpoint lists everything the key can call: embeddings, speech,
# images, moderation... Keep text chat models only.
_OPENAI_KEEP = re.compile(r"^(gpt-|o\d|chatgpt-)")
_OPENAI_DROP = (
    "audio", "realtime", "tts", "transcribe", "image", "search",
    "embedding", "instruct", "moderation", "codex", "deep-research",
    "computer-use",
)

# (url, headers, timeout) -> parsed JSON body. Injected in tests.
HttpGet = Callable[[str, dict, float], dict]


class CatalogError(Exception):
    """A fetch failed; the message is safe to show the operator."""


def cache_path() -> Path:
    appdata = os.environ.get("APPDATA", str(Path.home()))
    return Path(appdata) / "CopyTrades" / "cache" / "models.json"


# ---- Parsing ---------------------------------------------------------------

def filter_openai(rows: list[dict]) -> list[str]:
    """Chat-capable model ids from an OpenAI ``/v1/models`` payload,
    newest first."""
    kept = []
    for row in rows:
        mid = str(row.get("id", ""))
        if not _OPENAI_KEEP.match(mid) or any(t in mid for t in _OPENAI_DROP):
            continue
        kept.append((int(row.get("created") or 0), mid))
    kept.sort(key=lambda t: (-t[0], t[1]))
    return _dedupe(mid for _, mid in kept)


def parse_anthropic(rows: list[dict]) -> list[str]:
    """Model ids from an Anthropic ``/v1/models`` payload, newest first."""
    kept = [
        (str(row.get("created_at", "")), str(row.get("id", "")))
        for row in rows if str(row.get("id", "")).startswith("claude")
    ]
    kept.sort(key=lambda t: t[0], reverse=True)
    return _dedupe(mid for _, mid in kept)


def _dedupe(ids) -> list[str]:
    out: list[str] = []
    for mid in ids:
        if mid and mid not in out:
            out.append(mid)
    return out


# ---- Fetch -----------------------------------------------------------------

def _httpx_get(url: str, headers: dict, timeout: float) -> dict:
    import httpx
    try:
        r = httpx.get(url, headers=headers, timeout=timeout)
    except httpx.TimeoutException as e:
        raise CatalogError("timed out reaching the provider") from e
    except httpx.HTTPError as e:
        raise CatalogError(f"network error: {type(e).__name__}") from e
    if r.status_code in (401, 403):
        raise CatalogError("the API key was rejected")
    if r.status_code != 200:
        raise CatalogError(f"provider returned HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError as e:
        raise CatalogError("provider returned an unreadable response") from e


def fetch(
    provider: str, api_key: str, *,
    timeout: float = 10.0, http_get: HttpGet | None = None,
) -> list[str]:
    """Ask the provider which models this key can use. Raises
    ``CatalogError``; never returns an empty list."""
    if provider not in PROVIDERS:
        raise CatalogError(f"unknown provider: {provider}")
    if not api_key:
        raise CatalogError("no API key set")
    if provider == "openai":
        headers = {"Authorization": f"Bearer {api_key}"}
    else:
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    body = (http_get or _httpx_get)(_ENDPOINTS[provider], headers, timeout)
    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise CatalogError("provider returned an unexpected response")
    rows = [r for r in rows if isinstance(r, dict)]
    models = filter_openai(rows) if provider == "openai" else parse_anthropic(rows)
    if not models:
        raise CatalogError("provider returned no usable models")
    return models


# ---- Cache -----------------------------------------------------------------

def _read_cache() -> dict:
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_cache(data: dict) -> None:
    p = cache_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def fetched_at(provider: str) -> datetime | None:
    raw = (_read_cache().get(provider) or {}).get("fetched_at")
    try:
        ts = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return ts if ts.tzinfo else None


def is_stale(provider: str, *, now: datetime | None = None) -> bool:
    ts = fetched_at(provider)
    if ts is None:
        return True
    return (now or datetime.now(timezone.utc)) - ts > CACHE_TTL


def models(provider: str, *, first: tuple[str, ...] | list[str] = ()) -> list[str]:
    """Model ids to offer for ``provider``.

    Order: ``first`` (a dropdown's own recommended order), then the
    built-in names, then anything else the provider listed. The built-in
    names are always present, so this never returns an empty list.
    """
    entry = _read_cache().get(provider) or {}
    cached = entry.get("models") if isinstance(entry, dict) else None
    cached = [m for m in cached if isinstance(m, str)] if isinstance(cached, list) else []
    return _dedupe([*first, *FALLBACK.get(provider, ()), *cached])


def refresh(
    provider: str, api_key: str, *,
    timeout: float = 10.0, http_get: HttpGet | None = None,
) -> list[str]:
    """Fetch and cache the provider's models. Raises ``CatalogError`` and
    leaves the previous cache untouched on failure."""
    fetched = fetch(provider, api_key, timeout=timeout, http_get=http_get)
    data = _read_cache()
    data[provider] = {
        "models": fetched,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_cache(data)
    return fetched
