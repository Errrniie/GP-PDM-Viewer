r"""Tessellation cache (see ``docs/CACHE.md``). No Qt; uses OCP.

Typical use in the load worker::

    from pdm_viewer.cache import default_cache
    model = load_step(path, progress, cache=default_cache())
"""

from __future__ import annotations

from pathlib import Path

from pdm_viewer.cache.tessellation_cache import CacheError, TessellationCache, file_sha256

TESSELLATION_SUBDIR = "tessellation"
DEFAULT_MAX_BYTES = 2 * 1024 ** 3  # 2 GiB; least-recently-used entries are pruned after each write

__all__ = [
    "CacheError",
    "DEFAULT_MAX_BYTES",
    "TESSELLATION_SUBDIR",
    "TessellationCache",
    "default_cache",
    "default_cache_dir",
    "file_sha256",
]


def default_cache_dir() -> Path:
    r"""``<Settings.cache_dir>\tessellation`` (default ``%LOCALAPPDATA%\PDMViewer\cache\tessellation``)."""
    from pdm_viewer.config import load_settings

    return Path(load_settings().cache_dir) / TESSELLATION_SUBDIR


def default_cache() -> TessellationCache:
    """The application's tessellation cache, from the current settings."""
    return TessellationCache(default_cache_dir(), max_bytes=DEFAULT_MAX_BYTES)
