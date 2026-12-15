"""RedGIFs engine: resolves a gif id through the keyless public API
(temporary bearer token, no credentials) and streams the best rendition."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

from media_bot_v2.engines.base import (
    BaseEngine,
    CancellationToken,
    DownloadResult,
    DownloadTooLargeError,
    UnsupportedUrlError,
)
from media_bot_v2.engines.direct import _stream_to_file
from media_bot_v2.engines.safe_filename import build_safe_named_file
from media_bot_v2.engines.ssrf_guard import SSRFBlockedError, safe_request
from media_bot_v2.executor import run_in_thread
from media_bot_v2.telegram import texts

logger = logging.getLogger(__name__)

_API_BASE = "https://api.redgifs.com/v2"
_TIMEOUT = 20
_ID_RE = re.compile(r"^/(?:watch|ifr)/([A-Za-z0-9]+)/?$")
_TOKEN_FALLBACK_TTL = 3600.0
_TOKEN_SKEW = 120.0

_token_lock = threading.Lock()
_token: str | None = None
_token_expires_at = 0.0


class RedGifsDownloadError(Exception):
    """Raised with a classified, Hebrew, user-facing message."""


def _host_ok(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "redgifs.com" or host.endswith(".redgifs.com")


def extract_redgifs_id(url: str) -> str | None:
    if not _host_ok(url):
        return None
    try:
        match = _ID_RE.match(urlparse(url).path)
    except ValueError:
        return None
    return match.group(1).lower() if match else None


def matches_redgifs_url(url: str) -> bool:
    return extract_redgifs_id(url) is not None


def _api_get(path: str, headers: dict | None = None) -> requests.Response:
    try:
        return safe_request("GET", f"{_API_BASE}{path}", headers=headers, timeout=_TIMEOUT)
    except (requests.RequestException, SSRFBlockedError) as exc:
        raise RedGifsDownloadError(texts.REDGIFS_NETWORK_ERROR) from exc


def _get_token(force_refresh: bool = False) -> str:
    """Per-process cached temporary token, refreshed shortly before expiry."""
    global _token, _token_expires_at
    with _token_lock:
        if not force_refresh and _token and time.time() < _token_expires_at - _TOKEN_SKEW:
            return _token
        response = _api_get("/auth/temporary")
        try:
            if response.status_code == 429:
                raise RedGifsDownloadError(texts.REDGIFS_RATE_LIMITED)
            if response.status_code != 200:
                raise RedGifsDownloadError(texts.REDGIFS_NETWORK_ERROR)
            try:
                token = response.json()["token"]
            except (ValueError, KeyError, TypeError) as exc:
                raise RedGifsDownloadError(texts.REDGIFS_GENERIC_FAILURE) from exc
        finally:
            response.close()
        _token = token
        _token_expires_at = time.time() + _TOKEN_FALLBACK_TTL
        return token


def _reset_token_cache() -> None:
    global _token, _token_expires_at
    with _token_lock:
        _token = None
        _token_expires_at = 0.0


def _fetch_gif(gif_id: str) -> dict:
    for attempt in (0, 1):
        token = _get_token(force_refresh=attempt == 1)
        response = _api_get(f"/gifs/{gif_id}", headers={"Authorization": f"Bearer {token}"})
        try:
            status = response.status_code
            if status == 401 and attempt == 0:
                continue  # expired token: refresh once
            if status in (404, 410):
                raise RedGifsDownloadError(texts.REDGIFS_NOT_FOUND)
            if status == 429:
                raise RedGifsDownloadError(texts.REDGIFS_RATE_LIMITED)
            if status != 200:
                raise RedGifsDownloadError(texts.REDGIFS_NETWORK_ERROR)
            try:
                gif = response.json()["gif"]
            except (ValueError, KeyError, TypeError) as exc:
                raise RedGifsDownloadError(texts.REDGIFS_GENERIC_FAILURE) from exc
            if not isinstance(gif, dict):
                raise RedGifsDownloadError(texts.REDGIFS_NOT_FOUND)
            return gif
        finally:
            response.close()
    raise RedGifsDownloadError(texts.REDGIFS_NETWORK_ERROR)


def _rendition_urls(gif: dict) -> list[str]:
    """HD first, then SD (both carry audio when the gif has any), then the
    silent rendition as a last resort."""
    urls = gif.get("urls") or {}
    out: list[str] = []
    for key in ("hd", "sd", "silent"):
        value = urls.get(key)
        if isinstance(value, str) and value.lower().startswith("https://") and value not in out:
            out.append(value)
    return out


def _download_sync(url: str, dest_dir: Path, max_size: int | None, cancel_token, progress, loop):
    gif_id = extract_redgifs_id(url)
    if gif_id is None:
        raise UnsupportedUrlError(texts.UNSUPPORTED_URL)
    gif = _fetch_gif(gif_id)
    candidates = _rendition_urls(gif)
    if not candidates:
        raise RedGifsDownloadError(texts.REDGIFS_GENERIC_FAILURE)
    too_large: DownloadTooLargeError | None = None
    for media_url in candidates:
        try:
            result = _stream_to_file(media_url, dest_dir, max_size, cancel_token, progress, loop)
        except DownloadTooLargeError as exc:
            too_large = exc
            continue  # a smaller rendition may still fit
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status in (404, 410):
                raise RedGifsDownloadError(texts.REDGIFS_NOT_FOUND) from exc
            if status == 429:
                raise RedGifsDownloadError(texts.REDGIFS_RATE_LIMITED) from exc
            raise RedGifsDownloadError(texts.REDGIFS_NETWORK_ERROR) from exc
        except requests.RequestException as exc:
            raise RedGifsDownloadError(texts.REDGIFS_NETWORK_ERROR) from exc
        if result.file_paths:
            safe_name = build_safe_named_file(gif_id, suffix=Path(result.file_paths[0]).suffix or ".mp4")
            src = Path(result.file_paths[0])
            dst = src.with_name(safe_name)
            if dst != src:
                src.replace(dst)
                result.file_paths = [str(dst)]
        user = gif.get("userName")
        result.title = f"{gif_id} - {user}" if user else gif_id
        return result
    assert too_large is not None
    raise too_large


class RedGifsEngine(BaseEngine):
    name = "redgifs"
    supported_platforms = ("redgifs",)

    def __init__(self, *, max_download_size: int | None = None, progress=None) -> None:
        self._max_download_size = max_download_size
        self._progress = progress

    def matches(self, url: str) -> bool:
        return matches_redgifs_url(url)

    async def download(
        self,
        url: str,
        *,
        dest_dir: Path,
        cancel_token: CancellationToken | None = None,
    ) -> DownloadResult:
        if not self.matches(url):
            raise UnsupportedUrlError(texts.UNSUPPORTED_URL)
        dest_dir.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop() if self._progress is not None else None
        try:
            return await run_in_thread(
                _download_sync, url, dest_dir, self._max_download_size, cancel_token, self._progress, loop
            )
        except SSRFBlockedError as exc:
            raise UnsupportedUrlError(texts.UNSUPPORTED_URL) from exc
