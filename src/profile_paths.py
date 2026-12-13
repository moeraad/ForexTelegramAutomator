"""Where this destination's channel profile is, according to the config.

Kept apart from ``src.ai``, which loads a profile as soon as it is
imported; the phrase matcher needs only the path.
"""
from __future__ import annotations

from pathlib import Path

from src import config

_LEGACY_PROFILE_DIR = Path(__file__).resolve().parent.parent / "channels"


def resolve_profile_path_from_config() -> Path | None:
    """Look up this destination's profile via the config.

    A destination in stacks_config.json has a db_path. A Route ties a
    Channel to a Destination. Each Channel references a Profile, which
    carries the JSON file's path. So: match this DB against a
    Destination.db_path, find the first Route targeting that
    destination, walk to its Channel.profile_id → Profile.path.

    Returns None on any miss (config missing, no route here, profile
    file gone). Caller treats None as "fall through to other branches /
    raise the canonical error".
    """
    try:
        from src.app_config import load_app_config
        cfg = load_app_config()
        if cfg is None:
            return None
        my_db = Path(config.DB_PATH).resolve()
        dest_ids = {
            d.id for d in cfg.destinations
            if d.db_path and Path(d.db_path).resolve() == my_db
        }
        if not dest_ids:
            return None
        for route in cfg.routes:
            if route.destination_id not in dest_ids:
                continue
            channel = cfg.channel(route.channel_id)
            if channel is None:
                continue
            profile = cfg.profile(channel.profile_id)
            if profile is None or not profile.path:
                continue
            p = Path(profile.path)
            if p.exists():
                return p
            # Configured path missing (common after a PyInstaller bundle
            # was uninstalled while stacks_config.json kept the old
            # _internal/ path). Fall back to a same-name file in the
            # project's legacy channels/ folder, then in the stack's
            # APPDATA folder. Either is more useful than raising.
            fallbacks = [
                _LEGACY_PROFILE_DIR / p.name,
                Path(config.DB_PATH).parent / p.name,
            ]
            for fb in fallbacks:
                if fb.exists():
                    return fb
    except Exception:  # noqa: BLE001
        # config malformed or absent — fall through to legacy error.
        return None
    return None
