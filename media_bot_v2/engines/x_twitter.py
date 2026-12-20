"""X (Twitter) engine: resolves a tweet through keyless public embed APIs
(FxTwitter first, vxTwitter as fallback) and streams the video files.

Multi-media tweets: a link that names one item (`/video/2`, `/photo/1`)
downloads exactly that item, and a photo there is reported as "no video"
rather than swapped for some other item. A bare status link downloads every
video/GIF in the tweet in order (same as an Instagram carousel), skipping
photos. A tweet with photos or text only ends with a "no video" message.

Nothing here is cached: every download resolves the tweet afresh, so a
resolver failure is never remembered as a result.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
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

_FXTWITTER_API = "https://api.fxtwitter.com"
_VXTWITTER_API = "https://api.vxtwitter.com"
_TIMEOUT = 20
_HEADERS = {"User-Agent": "media-bot-v2/1.0", "Accept": "application/json"}

_HOSTS = frozenset(
    prefix + domain for domain in ("x.com", "twitter.com") for prefix in ("", "www.", "mobile.", "m.")
)
# /i/status/<id>, /i/web/status/<id>, /<user>/status/<id>, optionally
# followed by /video/<n> or /photo/<n> naming one media item (1-based).
_PATH_RE = re.compile(
    r"^/(?:i/web|i|(?P<user>[A-Za-z0-9_]{1,15}))/status(?:es)?/(?P<id>\d{1,20})"
    r"(?:/(?P<kind>video|photo)/(?P<index>[1-9]))?/?$"
)
_VIDEO_KINDS = ("video", "gif")


class XDownloadError(Exception):
    """Raised with a classified, Hebrew, user-facing message."""


class _ResolverUnavailable(Exception):
    """This resolver could not answer; the next one may."""


class _ResolverVerdict(Exception):
    """This resolver says the tweet is gone or protected. Kept soft because a
    resolver can answer 404 for a live tweet (seen from FxTwitter): the next
    resolver still gets a chance before the user sees the verdict."""


@dataclass(frozen=True)
class XLink:
    tweet_id: str
    screen_name: str | None = None
    # 1-based index into the tweet's media when the link names one item.
    media_index: int | None = None


@dataclass
class XMedia:
    kind: str  # "video" | "gif" | "photo"
    # Direct mp4 URLs, best quality first.
    variants: list[str] = field(default_factory=list)


@dataclass
class XTweet:
    tweet_id: str
    screen_name: str | None
    text: str
    media: list[XMedia]


def parse_x_url(url: str) -> XLink | None:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or host not in _HOSTS:
        return None
    match = _PATH_RE.match(parsed.path)
    if match is None:
        return None
    index = match.group("index")
    return XLink(
        tweet_id=match.group("id"),
        screen_name=match.group("user"),
        media_index=int(index) if index else None,
    )


def extract_x_id(url: str) -> str | None:
    link = parse_x_url(url)
    return link.tweet_id if link else None


def x_cache_id(url: str) -> str | None:
    """Cache identity: the tweet id, plus the item number when the link names
    one item (it delivers a different file than the bare status link). Host,
    handle and query string do not change the result, so they are left out."""
    link = parse_x_url(url)
    if link is None:
        return None
    return link.tweet_id if link.media_index is None else f"{link.tweet_id}/{link.media_index}"


def matches_x_url(url: str) -> bool:
    return parse_x_url(url) is not None


def _is_twimg_mp4(url: object) -> bool:
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return host.endswith(".twimg.com") and parsed.path.lower().endswith(".mp4")


def _get_json(url: str) -> tuple[int, object | None]:
    """One resolver HTTP call. Returns (status, parsed JSON or None when the
    body is not JSON). Transport failures mean the resolver is unavailable."""
    try:
        response = safe_request("GET", url, headers=_HEADERS, timeout=_TIMEOUT)
    except (requests.RequestException, SSRFBlockedError) as exc:
        raise _ResolverUnavailable(f"{url}: {type(exc).__name__}: {exc}") from exc
    try:
        content_type = (response.headers.get("Content-Type") or "").lower()
        data = None
        if "json" in content_type:
            try:
                data = response.json()
            except ValueError:
                data = None
        if data is None and "Failed to scan your link" in (response.text or ""):
            # vxTwitter answers an unknown/deleted/protected tweet with an
            # HTML embed page instead of a JSON error.
            data = {"_vx_scan_failed": True}
        return response.status_code, data
    finally:
        response.close()


def _resolve_fxtwitter(link: XLink) -> XTweet:
    # FxTwitter 404s the `/i/status/<id>` form; the handle form or a bare
    # `/status/<id>` is accepted.
    prefix = f"/{link.screen_name}" if link.screen_name else ""
    status, data = _get_json(f"{_FXTWITTER_API}{prefix}/status/{link.tweet_id}")
    if status == 404 and isinstance(data, dict):
        raise _ResolverVerdict(texts.X_NOT_FOUND)
    if status in (401, 403) and isinstance(data, dict):
        raise _ResolverVerdict(texts.X_PRIVATE)
    if status != 200 or not isinstance(data, dict) or not isinstance(data.get("tweet"), dict):
        raise _ResolverUnavailable(f"fxtwitter HTTP {status}")
    tweet = data["tweet"]
    media: list[XMedia] = []
    for item in (tweet.get("media") or {}).get("all") or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind not in _VIDEO_KINDS:
            media.append(XMedia(kind="photo"))
            continue
        ranked: list[tuple[int, str]] = []
        for fmt in item.get("formats") or item.get("variants") or []:
            if not isinstance(fmt, dict) or not _is_twimg_mp4(fmt.get("url")):
                continue
            try:
                bitrate = int(fmt.get("bitrate") or 0)
            except (TypeError, ValueError):
                bitrate = 0
            ranked.append((bitrate, fmt["url"]))
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        variants = [url for _, url in ranked]
        if _is_twimg_mp4(item.get("url")) and item["url"] not in variants:
            variants.insert(0, item["url"])
        media.append(XMedia(kind=kind, variants=variants))
    author = tweet.get("author") or {}
    return XTweet(
        tweet_id=str(tweet.get("id") or link.tweet_id),
        screen_name=author.get("screen_name") or link.screen_name,
        text=tweet.get("text") or "",
        media=media,
    )


def _resolve_vxtwitter(link: XLink) -> XTweet:
    status, data = _get_json(f"{_VXTWITTER_API}/i/status/{link.tweet_id}")
    if isinstance(data, dict) and data.get("_vx_scan_failed"):
        raise _ResolverVerdict(texts.X_UNAVAILABLE)
    if status != 200 or not isinstance(data, dict) or "tweetID" not in data:
        raise _ResolverUnavailable(f"vxtwitter HTTP {status}")
    media: list[XMedia] = []
    for item in data.get("media_extended") or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind not in _VIDEO_KINDS:
            media.append(XMedia(kind="photo"))
            continue
        url = item.get("url")
        media.append(XMedia(kind=kind, variants=[url] if _is_twimg_mp4(url) else []))
    return XTweet(
        tweet_id=str(data.get("tweetID") or link.tweet_id),
        screen_name=data.get("user_screen_name") or link.screen_name,
        text=data.get("text") or "",
        media=media,
    )


# Tried in order until one returns the tweet. FxTwitter first: it lists every
# mp4 bitrate, so an oversized video can fall back to a smaller rendition.
_RESOLVERS: tuple[Callable[[XLink], XTweet], ...] = (_resolve_fxtwitter, _resolve_vxtwitter)
# Most specific verdict wins when no resolver returned the tweet.
_VERDICT_RANK = (texts.X_PRIVATE, texts.X_NOT_FOUND, texts.X_UNAVAILABLE)


def resolve_tweet(link: XLink) -> XTweet:
    failures: list[str] = []
    verdicts: list[str] = []
    for resolver in _RESOLVERS:
        try:
            return resolver(link)
        except _ResolverUnavailable as exc:
            failures.append(str(exc))
        except _ResolverVerdict as exc:
            verdicts.append(str(exc))
            failures.append(f"{resolver.__name__}: verdict")
    logger.warning("No X resolver returned tweet %s: %s", link.tweet_id, "; ".join(failures))
    for text in _VERDICT_RANK:
        if text in verdicts:
            raise XDownloadError(text)
    raise XDownloadError(texts.X_RESOLVER_DOWN)


def _select_media(tweet: XTweet, link: XLink) -> list[tuple[int, XMedia]]:
    """(1-based position, item) pairs to download; never substitutes an item
    the link did not ask for."""
    if link.media_index is not None:
        if link.media_index > len(tweet.media):
            raise XDownloadError(texts.X_NO_VIDEO)
        item = tweet.media[link.media_index - 1]
        if item.kind not in _VIDEO_KINDS:
            raise XDownloadError(texts.X_NO_VIDEO)
        chosen = [(link.media_index, item)]
    else:
        chosen = [(pos, m) for pos, m in enumerate(tweet.media, start=1) if m.kind in _VIDEO_KINDS]
    if not chosen:
        raise XDownloadError(texts.X_NO_VIDEO)
    if any(not item.variants for _, item in chosen):
        raise XDownloadError(texts.X_GENERIC_FAILURE)
    return chosen


def _download_item(item: XMedia, dest_dir: Path, budget, cancel_token, progress, loop) -> tuple[str, str]:
    """Best variant that fits `budget`; returns (file path, chosen URL)."""
    too_large: DownloadTooLargeError | None = None
    for media_url in item.variants:
        try:
            result = _stream_to_file(media_url, dest_dir, budget, cancel_token, progress, loop)
        except DownloadTooLargeError as exc:
            too_large = exc
            continue  # a lower bitrate may still fit
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status in (404, 410):
                raise XDownloadError(texts.X_NOT_FOUND) from exc
            raise XDownloadError(texts.X_NETWORK_ERROR) from exc
        except requests.RequestException as exc:
            raise XDownloadError(texts.X_NETWORK_ERROR) from exc
        if not result.file_paths:
            raise XDownloadError(texts.X_GENERIC_FAILURE)
        return result.file_paths[0], media_url
    assert too_large is not None
    raise too_large


def _download_sync(url: str, dest_dir: Path, max_size: int | None, cancel_token, progress, loop):
    link = parse_x_url(url)
    if link is None:
        raise UnsupportedUrlError(texts.UNSUPPORTED_URL)
    tweet = resolve_tweet(link)
    chosen = _select_media(tweet, link)
    handle = tweet.screen_name or "x"
    paths: list[str] = []
    used = 0
    for position, item in chosen:
        budget = None if max_size is None else max(max_size - used, 0)
        path, media_url = _download_item(item, dest_dir, budget, cancel_token, progress, loop)
        logger.info("X tweet %s item %d resolved to %s", tweet.tweet_id, position, media_url)
        src = Path(path)
        used += src.stat().st_size
        tag = f" [{tweet.tweet_id}]" if len(chosen) == 1 else f" [{tweet.tweet_id}-{position}]"
        dst = src.with_name(build_safe_named_file(handle, suffix=f"{tag}.mp4"))
        if dst != src:
            src.replace(dst)
        paths.append(str(dst))
    first_line = next((line.strip() for line in tweet.text.splitlines() if line.strip()), "")
    title = first_line[:100] if first_line else f"@{handle} {tweet.tweet_id}"
    return DownloadResult(file_paths=paths, title=title)


class XEngine(BaseEngine):
    name = "x"
    supported_platforms = ("x",)

    def __init__(self, *, max_download_size: int | None = None, progress=None) -> None:
        self._max_download_size = max_download_size
        self._progress = progress

    def matches(self, url: str) -> bool:
        return matches_x_url(url)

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
