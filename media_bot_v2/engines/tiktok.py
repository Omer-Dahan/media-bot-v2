"""TikTok download engine backed by extraction providers with yt-dlp local fallback."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import yt_dlp

from media_bot_v2.engines.base import (
    BaseEngine,
    CancellationToken,
    DownloadResult,
    DownloadTooLargeError,
    RouteAttemptTracker,
    UnsupportedUrlError,
)
from media_bot_v2.engines.youtube import (
    _result_from_info,
    format_progress_text,
    summarize_provider_failure,
    summarize_ytdlp_failure,
)
from media_bot_v2.engines.ytdlp_support import (
    TRANSPORT_RETRIES,
    DownloadCancelledSignal,
    DownloadGuard,
    DownloadTooLargeSignal,
    YtdlpLoggerAdapter,
    remove_partial_files,
    safe_outtmpl,
    too_large_error,
)
from media_bot_v2.executor import run_in_thread
from media_bot_v2.providers.base import mask_secrets
from media_bot_v2.providers.downloader import download_provider_media
from media_bot_v2.providers.health import ProviderHealthTracker
from media_bot_v2.providers.registry import ProviderRegistry
from media_bot_v2.providers.tikwm import matches_tiktok_url
from media_bot_v2.telegram import texts

logger = logging.getLogger(__name__)

_PROGRESS_THROTTLE_SECONDS = 2.0


class TikTokDownloadError(Exception):
    """Raised with a classified, Hebrew user-facing error message."""


class TikTokEngine(BaseEngine):
    """TikTok engine trying configured external providers first, falling back to local yt-dlp."""

    name: str = "tiktok"
    supported_platforms: tuple[str, ...] = ("tiktok",)

    def __init__(
        self,
        *,
        registry: ProviderRegistry,
        health_tracker: ProviderHealthTracker,
        max_download_size: int,
        cookies_file: str | None = None,
        progress=None,
    ) -> None:
        self._registry = registry
        self._health_tracker = health_tracker
        self._max_download_size = max_download_size
        self._cookies_file = cookies_file
        self._progress = progress

    def matches(self, url: str) -> bool:
        return matches_tiktok_url(url)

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

        candidates = self._registry.get_providers_for_platform("tiktok")
        ordered_providers = self._health_tracker.order_for("tiktok", candidates)

        tracker = RouteAttemptTracker()
        attempted_providers: set[str] = set()

        for provider in ordered_providers:
            if cancel_token is not None and cancel_token.is_set():
                break
            if not provider.matches(url):
                logger.info("Skipping TikTok provider %s for %s: URL capability not supported", provider.name, url)
                continue
            if provider.name.lower() in attempted_providers:
                continue
            attempted_providers.add(provider.name.lower())

            start_time = time.monotonic()
            try:
                logger.info("Attempting TikTok provider %s for %s", provider.name, url)
                res = await provider.fetch(url)
                dl_result = await download_provider_media(
                    res,
                    dest_dir=dest_dir,
                    max_size=self._max_download_size,
                    cancel_token=cancel_token,
                    progress=self._progress,
                )
                elapsed = time.monotonic() - start_time
                self._health_tracker.record_success(provider.name, "tiktok", elapsed)
                logger.info(
                    "TikTok provider %s succeeded in %.2fs for %s",
                    provider.name,
                    elapsed,
                    url,
                )
                return dl_result
            except DownloadTooLargeError:
                raise
            except Exception as exc:  # noqa: BLE001 - any provider failure must fall through to next candidate
                elapsed = time.monotonic() - start_time
                # Provider errors routinely embed the full request URL
                # (`requests` puts it straight into connection/HTTP exception
                # messages) - mask any query-string secret before this
                # reaches a log line or the provider_health.last_error column.
                safe_exc_text = mask_secrets(str(exc))
                logger.warning(
                    "TikTok provider %s failed for %s (took %.2fs): %s",
                    provider.name,
                    url,
                    elapsed,
                    safe_exc_text,
                )
                self._health_tracker.record_failure(provider.name, "tiktok", safe_exc_text)
                tracker.record(provider.name, summarize_provider_failure(exc))

        if cancel_token is not None and cancel_token.is_set():
            return DownloadResult(file_paths=[])

        # All providers failed or were suppressed; try local yt-dlp engine
        logger.info("All TikTok providers failed for %s, falling back to local yt-dlp", url)
        loop = asyncio.get_running_loop()
        try:
            return await run_in_thread(self._download_local_sync, url, dest_dir, loop, cancel_token)
        except DownloadTooLargeError:
            raise
        except Exception as exc:
            logger.warning("Local TikTok engine failed for %s: %s", url, exc)
            tracker.record("גיבוי מקומי", summarize_ytdlp_failure(exc))
            raise TikTokDownloadError(tracker.format_summary()) from exc

    def _make_progress_hook(
        self,
        loop: asyncio.AbstractEventLoop,
        guard: DownloadGuard,
    ):
        """Mirrors youtube.YouTubeEngine._make_progress_hook so the local
        TikTok fallback shows the same bar/percent/speed/ETA as YouTube and
        Instagram instead of a static message - without ever skipping
        `guard.check`, which enforces the size ceiling and must run on every
        callback regardless of whether a progress reporter is attached."""
        state = {"last_forward": 0.0}

        def hook(d: dict) -> None:
            guard.check(d)
            if self._progress is None:
                return
            text = format_progress_text(d, self._progress)
            if text is None:
                return
            now = time.monotonic()
            if d.get("status") != "downloading" or now - state["last_forward"] >= _PROGRESS_THROTTLE_SECONDS:
                state["last_forward"] = now
                try:
                    coro = self._progress.update(text, is_terminal=False)
                except TypeError:
                    coro = self._progress.update(text)
                asyncio.run_coroutine_threadsafe(coro, loop)

        return hook

    def _build_local_ydl_opts(
        self,
        dest_dir: Path,
        guard: DownloadGuard,
        loop: asyncio.AbstractEventLoop | None,
    ) -> dict:
        if loop is not None and self._progress is not None:
            hooks = [self._make_progress_hook(loop, guard)]
        else:
            hooks = [guard.check]
        ydl_opts: dict = {
            "outtmpl": safe_outtmpl(dest_dir),
            "quiet": True,
            "no_warnings": False,
            "logger": YtdlpLoggerAdapter(),
            "noprogress": True,
            "noplaylist": True,
            "progress_hooks": hooks,
            "match_filter": guard.match_filter(),
            "retries": TRANSPORT_RETRIES,
            "fragment_retries": TRANSPORT_RETRIES,
        }
        if self._cookies_file:
            ydl_opts["cookiefile"] = self._cookies_file
        return ydl_opts

    def _download_local_sync(
        self,
        url: str,
        dest_dir: Path,
        loop: asyncio.AbstractEventLoop | None = None,
        cancel_token: CancellationToken | None = None,
    ) -> DownloadResult:
        if cancel_token is not None and cancel_token.is_set():
            return DownloadResult(file_paths=[])

        guard = DownloadGuard(self._max_download_size, cancel_token)
        ydl_opts = self._build_local_ydl_opts(dest_dir, guard, loop)

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
            try:
                return _result_from_info(info)
            except Exception:
                if guard.oversize:
                    raise too_large_error(guard.oversize[0]) from None
                raise
        except DownloadCancelledSignal:
            logger.info("TikTok download cancelled by timeout budget")
            return DownloadResult(file_paths=[])
        except DownloadTooLargeSignal as exc:
            raise too_large_error(exc) from exc
        except yt_dlp.utils.DownloadError as exc:
            if isinstance(exc.__cause__, DownloadCancelledSignal):
                logger.info("TikTok download cancelled by timeout budget")
                return DownloadResult(file_paths=[])
            if isinstance(exc.__cause__, DownloadTooLargeSignal):
                raise too_large_error(exc.__cause__) from exc
            if guard.oversize:
                raise too_large_error(guard.oversize[0]) from exc
            raise
        finally:
            remove_partial_files(dest_dir)
