"""Cached official dataset download helper for file-based sources."""
import os
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent.parent


def cache_dir() -> Path:
    override = os.environ.get("MEDGUARD_CACHE_DIR")
    path = Path(override) if override else APP_DIR / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_cached_file(client, url, filename, *, max_age_seconds=86400, force=False, timeout=120):
    """Download url into the cache folder and return the local path.

    A fresh cached copy is reused to avoid repeated large downloads.
    """
    path = cache_dir() / filename
    if path.exists() and not force:
        age = time.time() - path.stat().st_mtime
        if age <= max_age_seconds and path.stat().st_size > 0:
            return path
    response = client.request(
        "GET", url, headers={"User-Agent": "MedGuard/2.0 ingestion"}, timeout=timeout
    )
    content = getattr(response, "content", None)
    if content is None:
        text = getattr(response, "text", "")
        content = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    if not content:
        raise ValueError(f"Downloaded file is empty: {url}")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(content)
    tmp.replace(path)
    return path
