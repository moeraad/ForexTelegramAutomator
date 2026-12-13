"""Model catalog: provider model lists, filtered, cached, with fallback."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src import model_catalog as mc


@pytest.fixture(autouse=True)
def _appdata(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))


OPENAI_BODY = {"data": [
    {"id": "gpt-5", "created": 300},
    {"id": "gpt-6", "created": 900},
    {"id": "gpt-5-nano", "created": 310},
    {"id": "o4-mini", "created": 200},
    {"id": "text-embedding-3-small", "created": 950},
    {"id": "gpt-4o-audio-preview", "created": 940},
    {"id": "gpt-4o-realtime-preview", "created": 930},
    {"id": "gpt-image-1", "created": 920},
    {"id": "tts-1", "created": 910},
    {"id": "whisper-1", "created": 905},
    {"id": "omni-moderation-latest", "created": 904},
    {"id": "gpt-3.5-turbo-instruct", "created": 100},
    {"id": "gpt-5", "created": 300},
]}
ANTHROPIC_BODY = {"data": [
    {"id": "claude-sonnet-4-6", "created_at": "2026-02-01T00:00:00Z"},
    {"id": "claude-nova-9", "created_at": "2026-11-01T00:00:00Z"},
    {"id": "not-a-model", "created_at": "2026-12-01T00:00:00Z"},
]}


def _get(body, seen=None):
    def http_get(url, headers, timeout):
        if seen is not None:
            seen.append((url, headers))
        return body
    return http_get


def test_openai_list_keeps_chat_models_newest_first():
    assert mc.filter_openai(OPENAI_BODY["data"]) == [
        "gpt-6", "gpt-5-nano", "gpt-5", "o4-mini",
    ]


def test_anthropic_list_keeps_claude_models_newest_first():
    assert mc.parse_anthropic(ANTHROPIC_BODY["data"]) == [
        "claude-nova-9", "claude-sonnet-4-6",
    ]


def test_fetch_sends_each_providers_auth_header():
    seen: list = []
    mc.fetch("openai", "KEY", http_get=_get(OPENAI_BODY, seen))
    mc.fetch("anthropic", "KEY", http_get=_get(ANTHROPIC_BODY, seen))
    (o_url, o_headers), (a_url, a_headers) = seen
    assert o_url.startswith("https://api.openai.com/") and o_headers == {"Authorization": "Bearer KEY"}
    assert a_url.startswith("https://api.anthropic.com/") and a_headers["x-api-key"] == "KEY"


@pytest.mark.parametrize("provider, key, body", [
    ("openai", "", OPENAI_BODY),                 # no key
    ("mistral", "KEY", OPENAI_BODY),             # unknown provider
    ("openai", "KEY", {"error": "nope"}),        # unexpected shape
    ("openai", "KEY", {"data": [{"id": "tts-1"}]}),  # nothing usable
])
def test_fetch_failures_raise_catalog_error(provider, key, body):
    with pytest.raises(mc.CatalogError):
        mc.fetch(provider, key, http_get=_get(body))


def test_nothing_is_offered_before_a_fetch():
    assert mc.models("openai") == []
    assert mc.is_stale("openai")


def test_refresh_caches_only_what_the_provider_listed():
    mc.refresh("openai", "KEY", http_get=_get(OPENAI_BODY))
    assert mc.models("openai") == ["gpt-6", "gpt-5-nano", "gpt-5", "o4-mini"]
    assert not mc.is_stale("openai")
    assert mc.is_stale("anthropic")          # per provider
    # The key is never written to the cache file.
    assert "KEY" not in mc.cache_path().read_text(encoding="utf-8")


@pytest.mark.parametrize("model", [
    "gpt-4o", "gpt-4.1-mini", "gpt-5.4-pro", "gpt-live-1", "gpt-5-chat-latest",
    "chatgpt-4o-latest", "gpt-5-search-api",
])
def test_models_the_app_cannot_call_are_not_offered(model):
    assert not mc.usable_openai(model)


def test_cache_goes_stale_after_the_ttl():
    mc.refresh("openai", "KEY", http_get=_get(OPENAI_BODY))
    later = datetime.now(timezone.utc) + mc.CACHE_TTL + timedelta(minutes=1)
    assert mc.is_stale("openai", now=later)


def test_failed_refresh_keeps_the_previous_cache():
    mc.refresh("openai", "KEY", http_get=_get(OPENAI_BODY))
    with pytest.raises(mc.CatalogError):
        mc.refresh("openai", "KEY", http_get=_get({"data": []}))
    assert "gpt-6" in mc.models("openai")


def test_corrupt_cache_reads_as_empty():
    p = mc.cache_path()
    p.parent.mkdir(parents=True)
    p.write_text("{not json", encoding="utf-8")
    assert mc.models("anthropic") == []
    p.write_text(json.dumps({"openai": {"models": "oops", "fetched_at": 5}}), encoding="utf-8")
    assert mc.models("openai") == []
    assert mc.is_stale("openai")
