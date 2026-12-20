"""Request router: Telethon event handlers wired to commands, the settings
menu, the YouTube quality-select menu (UI only - the YouTube engine itself
lands in M2), and the direct-link download pipeline, which is the one
engine implemented end-to-end in M1 (spec/SPEC.md M1 item 7).
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from telethon import Button, TelegramClient, events
from telethon.errors import MessageNotModifiedError, RPCError

from media_bot_v2.cache.video_cache import VideoCacheStore, compute_cache_key
from media_bot_v2.credits.exceptions import (
    BandwidthExhaustedException,
    CreditsExhaustedException,
    UserBlockedException,
)
from media_bot_v2.credits.service import BYTES_PER_MB, CreditsService, credits_for_sizes
from media_bot_v2.db.models import Setting
from media_bot_v2.db.session import session_scope
from media_bot_v2.engines.base import (
    BaseEngine,
    CancellationToken,
    DownloadTooLargeError,
    NotMediaContentError,
    UnsupportedUrlError,
)
from media_bot_v2.engines.direct import DirectDownloadError, DirectEngine, classify_http_error
from media_bot_v2.engines.facebook import (
    FacebookDownloadError,
    FacebookEngine,
    extract_facebook_id,
    matches_facebook_url,
)
from media_bot_v2.engines.hls import (
    HlsDownloadError,
    HlsUnsupportedError,
    HlsWindowInfo,
    analyze_hls_window,
    download_hls_window,
    probe_hls_signal,
)
from media_bot_v2.engines.instagram import (
    InstagramDownloadError,
    InstagramEngine,
    extract_instagram_id,
    matches_instagram_url,
)
from media_bot_v2.engines.page_scan import MediaCandidate, scan_page
from media_bot_v2.engines.reddit import (
    RedditDownloadError,
    RedditEngine,
    extract_reddit_id,
    matches_reddit_url,
)
from media_bot_v2.engines.redgifs import RedGifsEngine, matches_redgifs_url
from media_bot_v2.engines.ssrf_guard import SSRFBlockedError
from media_bot_v2.engines.tiktok import TikTokDownloadError, TikTokEngine
from media_bot_v2.engines.x_twitter import XDownloadError, XEngine, matches_x_url, x_cache_id
from media_bot_v2.engines.youtube import (
    YouTubeDownloadError,
    YouTubeEngine,
    extract_video_id,
    fetch_title_duration,
    is_playlist_url,
)
from media_bot_v2.executor import run_in_thread
from media_bot_v2.logging_setup import request_log_scope
from media_bot_v2.pipeline import DownloadPipeline, TracebackMark
from media_bot_v2.providers.health import ProviderHealthTracker
from media_bot_v2.providers.registry import ProviderRegistry
from media_bot_v2.queue.limiter import ConcurrencyLimiter
from media_bot_v2.telegram import settings_menu, texts
from media_bot_v2.telegram.admin import register_admin_handlers
from media_bot_v2.telegram.callback_data import decode, encode
from media_bot_v2.telegram.delivery import DeliveryOptions
from media_bot_v2.telegram.error_report import ErrorReporter, classify_kind
from media_bot_v2.telegram.flood_wait import (
    FLOOD_WAIT_ERRORS,
    call_with_flood_retry,
    get_flood_wait_seconds,
)
from media_bot_v2.telegram.page_menu import build_markup, parse_selection
from media_bot_v2.telegram.progress import MessageProgressReporter, variant_key_for
from media_bot_v2.telegram.quality_menu import QualitySelectionStore, build_quality_markup
from media_bot_v2.telegram.retry import (
    RetryStore,
    build_retry_markup,
    is_hopeless_failure,
)
from media_bot_v2.telegram.uploader import TelethonUploader

logger = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://\S+")
YOUTUBE_HOSTS = ("youtube.com", "youtu.be")
TIKTOK_HOSTS = ("tiktok.com", "douyin.com")
INSTAGRAM_HOSTS = ("instagram.com", "instagr.am")
FACEBOOK_HOSTS = ("facebook.com", "fb.com", "fb.watch", "fb.me")
REDDIT_HOSTS = ("reddit.com", "redd.it")
REDGIFS_HOSTS = ("redgifs.com",)
X_HOSTS = ("x.com", "twitter.com")

# The quality menu waits at most this long for the real title/duration; past
# it the menu goes out with its placeholders (see fetch_title_duration).
MENU_LOOKUP_TIMEOUT_SECONDS = 8.0
MENU_STATUS_TIMEOUT_SECONDS = 12.0
_MARKDOWN_SPECIALS = str.maketrans({"*": " ", "_": " ", "`": "'", "[": "(", "]": ")"})

# Single source of truth for kind -> text -> retryable lives in
# telegram/texts.py (HLS_KIND_TEXT / HLS_KIND_RETRYABLE), shared with
# engines/direct.py and pipeline.py. `_HLS_FAILURE_TEXT_KINDS` is the reverse
# lookup `get_failure_buttons` needs: given the rendered text on a failed
# progress message, which kind (if any) produced it.
_HLS_FAILURE_TEXT_KINDS = {message: kind for kind, message in texts.HLS_KIND_TEXT.items()}


def _hls_retry_is_offered(kind: str) -> bool:
    return texts.hls_retry_offered(kind)


def _hls_failure_text(kind: str) -> str:
    return texts.hls_failure_text(kind)


def _host_matches(url: str, hosts: tuple[str, ...]) -> bool:
    try:
        host = urlparse(url).netloc.split(":")[0].lower()
    except (ValueError, AttributeError):
        return False
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in hosts)


def _infer_platform(url: str) -> str:
    """Best-effort platform guess for a URL whose handling branch is no
    longer known - used only by url_handler's outer failure report, where
    the exception may have happened before (or after) the branch that would
    have told us for certain."""
    if _host_matches(url, YOUTUBE_HOSTS):
        return "youtube"
    if _host_matches(url, TIKTOK_HOSTS):
        return "tiktok"
    if _host_matches(url, INSTAGRAM_HOSTS):
        return "instagram"
    if _host_matches(url, FACEBOOK_HOSTS):
        return "facebook"
    if _host_matches(url, REDDIT_HOSTS):
        return "reddit"
    if _host_matches(url, REDGIFS_HOSTS) and matches_redgifs_url(url):
        return "redgifs"
    if _host_matches(url, X_HOSTS) and matches_x_url(url):
        return "x"
    return "direct"


def _sender_info(event) -> tuple[str | None, str | None]:
    sender = event.sender
    return getattr(sender, "first_name", None), getattr(sender, "username", None)


def _display_name(first_name: str | None, username: str | None) -> str:
    name = (first_name or "").strip()
    if username:
        name = f"{name} @{username}".strip()
    return name


def _contact_buttons() -> list[list[Button]]:
    return [[Button.url(texts.CREDITS_BUTTON, texts.CONTACT_URL)]]


CANCEL_CALLBACK_DATA = encode("cancel")


def _cancel_markup() -> list[list[Button]]:
    return [[Button.inline(texts.CANCEL_BUTTON, CANCEL_CALLBACK_DATA)]]


@dataclass
class _ActiveRequest:
    """One in-flight, cancellable `pipeline.run()` call: the task the ❌
    button can `.cancel()`, who is allowed to press it, and the progress
    message so the button press can confirm the cancellation immediately
    instead of waiting for the task's own unwind to get there."""

    task: asyncio.Task
    owner_id: int
    progress: MessageProgressReporter


@dataclass(frozen=True)
class _PendingHlsConfirmation:
    url: str
    owner_id: int
    analysis: HlsWindowInfo
    created_at: float


@dataclass(frozen=True)
class _PendingPageScan:
    url: str
    owner_id: int
    candidates: tuple[MediaCandidate, ...]
    created_at: float


class _HlsWindowEngine(BaseEngine):
    name = "direct"

    def __init__(
        self,
        *,
        window_seconds: float | None,
        max_download_size: int,
        segment_workers: int,
        max_gap_ratio: float,
        max_height: int = 720,
        max_playlist_depth: int = 3,
        max_playlist_bytes: int = 4 * 1024 * 1024,
        max_segments: int = 10_000,
    ) -> None:
        self._window_seconds = window_seconds
        self._max_download_size = max_download_size
        self._segment_workers = segment_workers
        self._max_gap_ratio = max_gap_ratio
        self._max_height = max_height
        self._max_playlist_depth = max_playlist_depth
        self._max_playlist_bytes = max_playlist_bytes
        self._max_segments = max_segments

    def matches(self, url: str) -> bool:
        return True

    async def download(
        self,
        url: str,
        *,
        dest_dir: Path,
        cancel_token: CancellationToken | None = None,
    ):
        try:
            return await run_in_thread(
                download_hls_window,
                url,
                dest_dir,
                self._max_download_size,
                cancel_token,
                self._window_seconds,
                segment_workers=self._segment_workers,
                max_gap_ratio=self._max_gap_ratio,
                max_height=self._max_height,
                max_playlist_depth=self._max_playlist_depth,
                max_playlist_bytes=self._max_playlist_bytes,
                max_segments=self._max_segments,
            )
        except HlsUnsupportedError as exc:
            raise HlsUnsupportedError(exc.kind, _hls_failure_text(exc.kind)) from exc
        except DownloadTooLargeError as exc:
            raise DownloadTooLargeError(_hls_failure_text("size_cap")) from exc
        except HlsDownloadError as exc:
            logger.warning("HLS live-window transient download failure for %s: %s", url, exc)
            wrapped = HlsDownloadError(texts.DOWNLOAD_FAILED)
            wrapped.logged_by_engine = True
            raise wrapped from exc
        except SSRFBlockedError as exc:
            logger.warning("Blocked SSRF attempt in HLS live window for %s: %s", url, exc)
            raise UnsupportedUrlError(texts.UNSUPPORTED_URL) from exc
        except requests.HTTPError as exc:
            classified = classify_http_error(exc, url)
            if classified is exc:
                raise
            raise classified from exc


def _format_duration(seconds: float) -> str:
    total_seconds = max(0, round(seconds))
    minutes, seconds = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def _hls_quality(info: HlsWindowInfo) -> str:
    if info.selected_variant_resolution is not None:
        return f"{info.selected_variant_resolution[1]}p"
    return "איכות לא ידועה"


def _hls_confirmation_markup(info: HlsWindowInfo) -> list[list[Button]]:
    duration = _format_duration(info.window_duration)
    rows = [[Button.inline(texts.HLS_CONFIRM_WHOLE.format(duration=duration), encode("hlsc", "all"))]]
    if info.window_duration > 30 * 60:
        rows.append([Button.inline(texts.HLS_CONFIRM_LAST_30, encode("hlsc", "1800"))])
    if info.window_duration > 10 * 60:
        rows.append([Button.inline(texts.HLS_CONFIRM_LAST_10, encode("hlsc", "600"))])
    rows.append([Button.inline(texts.HLS_CONFIRM_CANCEL, encode("hlsc", "cancel"))])
    return rows


async def _run_cancellable(
    active: dict[tuple[int, int], _ActiveRequest],
    *,
    chat_id: int,
    message: Any,
    owner_id: int,
    progress: MessageProgressReporter,
    coro: Awaitable[None],
) -> None:
    """Runs `coro` (a `pipeline.run(...)` call) as a task registered under
    `message` for the ❌ cancel button, so a button press can interrupt it via
    `task.cancel()`. The pipeline's own `except asyncio.CancelledError`
    handler (media_bot_v2/pipeline.py) takes care of stopping the
    download/upload, charging for whatever was already delivered, and
    deleting local files - this just wires the button to that existing path.

    Degrades to a plain `await coro` (no cancel button support) if `message`
    has no `id` - the last-resort fallback in quality_pick_handler when even
    `event.respond` failed can leave `message` as the event itself.
    """
    message_id = getattr(message, "id", None)
    if message_id is None:
        await coro
        return

    key = (chat_id, message_id)
    task: asyncio.Task = asyncio.create_task(coro)
    active[key] = _ActiveRequest(task=task, owner_id=owner_id, progress=progress)
    try:
        await task
    except asyncio.CancelledError:
        # Cancelled via the button (nothing else cancels this task): treat it
        # as a handled outcome, not a failure to propagate as an error.
        if not progress.is_terminal_completed:
            try:
                await progress.update(texts.REQUEST_CANCELLED, is_terminal=True)
            except Exception:
                logger.debug("Failed to update progress after cancellation", exc_info=True)
    finally:
        active.pop(key, None)


async def _safe_answer_callback(
    event: events.CallbackQuery.Event,
    *args: Any,
    max_wait_seconds: float = 10.0,
    sleep_func: Callable[[float], Awaitable[None]] | None = None,
    **kwargs: Any,
) -> None:
    deadline = time.monotonic() + max_wait_seconds
    remaining = max_wait_seconds
    sleeper = sleep_func or asyncio.sleep
    attempts = 0
    while True:
        try:
            await event.answer(*args, **kwargs)
            return
        except FLOOD_WAIT_ERRORS as exc:
            attempts += 1
            wait_seconds = get_flood_wait_seconds(exc)
            remaining = min(remaining, deadline - time.monotonic())
            if attempts > 5 or wait_seconds > remaining or remaining <= 0:
                logger.debug(
                    "Telegram flood wait on event.answer (%s: %ss) exceeded total limit (remaining: %.1fs); proceeding",
                    type(exc).__name__,
                    wait_seconds,
                    remaining,
                )
                return
            await sleeper(wait_seconds)
            remaining -= wait_seconds
        except Exception:
            logger.debug("Failed to answer callback query (ignored so flow continues)", exc_info=True)
            return


async def _report_quota_error(
    progress: MessageProgressReporter,
    exc: Exception,
    *,
    user_id: int,
    credits_service: CreditsService,
) -> None:
    if isinstance(exc, CreditsExhaustedException):
        used_bytes, quota_bytes, next_reset_at = exc.used_bytes, exc.quota_bytes, exc.next_reset_at
        if used_bytes is None or quota_bytes is None or next_reset_at is None:
            try:
                status = credits_service.weekly_status(user_id)
            except SQLAlchemyError:
                logger.warning("Could not load weekly quota for exhaustion message", exc_info=True)
            else:
                if status is not None:
                    used_bytes, quota_bytes, next_reset_at = status.used_bytes, status.quota_bytes, status.next_reset_at

        message = texts.CREDITS_EXHAUSTED
        if used_bytes is not None and quota_bytes is not None and next_reset_at is not None:
            message = texts.format_credits_exhausted(
                used_bytes=used_bytes, quota_bytes=quota_bytes, next_reset_at=next_reset_at
            )
        await progress.update(message, buttons=_contact_buttons(), is_terminal=True)
    elif isinstance(exc, BandwidthExhaustedException):
        await progress.update(str(exc), buttons=_contact_buttons(), is_terminal=True)
    else:
        await progress.update(str(exc), is_terminal=True)


def register_handlers(
    client: TelegramClient,
    *,
    session_factory: sessionmaker,
    credits_service: CreditsService,
    free_download: int,
    pipeline: DownloadPipeline,
    archive_channel: int | str | None,
    upload_workers: int = 1,
    upload_connections: int = 1,
    max_download_size: int,
    mb_per_credit: int = 200,
    hls_segment_workers: int = 8,
    hls_max_gap_ratio: float = 0.02,
    hls_window_sample_requests: int = 6,
    hls_confirm_ttl_seconds: int = 600,
    hls_max_height: int = 720,
    hls_max_playlist_depth: int = 3,
    hls_max_playlist_bytes: int = 4 * 1024 * 1024,
    hls_max_segments: int = 10_000,
    limiter: ConcurrencyLimiter | None = None,
    force_ipv4: bool = False,
    youtube_cookies_file: str | None = None,
    potoken: str | None = None,
    video_cache_store: VideoCacheStore | None = None,
    youtube_player_client: str | None = None,
    youtube_js_runtimes: str | None = None,
    youtube_remote_components: str | None = None,
    health_tracker: ProviderHealthTracker | None = None,
    registry: ProviderRegistry | None = None,
    tiktok_cookies_file: str | None = None,
    instagram_cookies_file: str | None = None,
    facebook_cookies_file: str | None = None,
    reddit_client_id: str | None = None,
    reddit_client_secret: str | None = None,
    reddit_user_agent: str | None = None,
    reddit_max_height: int = 720,
    retry_store: RetryStore | None = None,
    error_reporter: ErrorReporter | None = None,
    request_log_max_lines: int = 300,
    page_scan_enabled: bool = True,
    page_scan_timeout: float = 15.0,
    page_scan_max_bytes: int = 3_145_728,
    page_scan_max_candidates: int = 20,
    page_scan_ttl_seconds: int = 600,
    page_scan_max_per_hour: int = 20,
    owner_ids: list[int] | None = None,
    uv_bin: str | None = None,
    admin_exit: Callable[[], None] | None = None,
) -> None:
    quality_store = QualitySelectionStore()
    if retry_store is None:
        retry_store = RetryStore()
    # Keyed by (chat_id, progress message id) - the same pair a CallbackQuery
    # event reports for the message its button sits under, so the cancel
    # handler needs no id encoded into callback_data at all.
    active_cancellations: dict[tuple[int, int], _ActiveRequest] = {}
    pending_hls_confirmations: dict[tuple[int, int], _PendingHlsConfirmation] = {}
    pending_page_scans: dict[tuple[int, int], _PendingPageScan] = {}
    page_scan_hits: dict[int, list[float]] = {}

    def _sweep_expired_hls_confirmations(*, except_key: tuple[int, int] | None = None) -> None:
        """Nobody presses a confirmation button on most expired entries (the
        handler below only ever evicts the one key it was invoked for) -
        without this, a long-running process accumulates one stale entry per
        ignored live-window prompt forever. Called on every new preflight
        and on every button press, so the dict never outgrows actual
        traffic. `except_key` keeps the handler's own entry around long
        enough for it to run its own TTL check and give that specific
        message its own "expired" edit, instead of a generic no-op."""
        now = time.monotonic()
        expired = [
            key
            for key, pending in pending_hls_confirmations.items()
            if key != except_key and now - pending.created_at > hls_confirm_ttl_seconds
        ]
        for key in expired:
            pending_hls_confirmations.pop(key, None)

    def _sweep_expired_page_scans(*, except_key: tuple[int, int] | None = None) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, pending in pending_page_scans.items()
            if key != except_key and now - pending.created_at > page_scan_ttl_seconds
        ]
        for key in expired:
            pending_page_scans.pop(key, None)

    def _page_scan_allowed(user_id: int) -> bool:
        now = time.monotonic()
        hits = [t for t in page_scan_hits.get(user_id, []) if now - t <= 3600]
        if len(hits) >= page_scan_max_per_hour:
            page_scan_hits[user_id] = hits[-page_scan_max_per_hour:]
            return False
        hits.append(now)
        page_scan_hits[user_id] = hits[-page_scan_max_per_hour:]
        return True

    direct_engine = DirectEngine(
        max_download_size=max_download_size,
        hls_segment_workers=hls_segment_workers,
        hls_max_gap_ratio=hls_max_gap_ratio,
        hls_max_height=hls_max_height,
        hls_max_playlist_depth=hls_max_playlist_depth,
        hls_max_playlist_bytes=hls_max_playlist_bytes,
        hls_max_segments=hls_max_segments,
    )
    if limiter is None:
        limiter = ConcurrencyLimiter(global_limit=100, per_user_limit=2)
    register_admin_handlers(
        client,
        owner_ids=owner_ids or [],
        limiter=limiter,
        archive_channel=archive_channel,
        uv_bin=uv_bin,
        **({"exit_func": admin_exit} if admin_exit is not None else {}),
    )
    if video_cache_store is None:
        video_cache_store = VideoCacheStore(session_factory)
    if health_tracker is None:
        health_tracker = ProviderHealthTracker(session_factory)
    if registry is None:
        # An empty registry has no providers registered for any platform, so
        # get_providers_for_platform() always returns [] and TikTok/YouTube
        # fallback silently never leaves local yt-dlp. That is fine for tests
        # that don't exercise provider fallback, but it must never happen
        # quietly in a real deployment - see README "Provider registry
        # default" for the intentional-vs-accidental distinction.
        logger.warning(
            "register_handlers() called without a registry - external extraction "
            "providers (TikWM, ytmp3, cobalt, etc.) are DISABLED for this process; "
            "TikTok/YouTube downloads will only use local yt-dlp. Pass "
            "registry=build_provider_registry(settings) to enable provider fallback."
        )
        registry = ProviderRegistry()

    def settings_text(user_id: int, setting: Setting) -> str:
        # Read the balance from the DB on every render (the service keeps no
        # cache), so it reflects the latest charge. Hidden when credits do not
        # apply to this user (ENABLE_VIP off, or an owner): the balance is inf.
        body = settings_menu.describe_settings(setting)
        remaining = credits_service.get_total_credits(user_id)
        if not math.isfinite(remaining):
            return body
        return body + "\n\n" + texts.SETTINGS_CREDITS.format(credits=int(remaining))

    def load_delivery(user_id: int, *, first_name: str | None, username: str | None) -> DeliveryOptions:
        """Create the user row if needed and snapshot their saved settings."""
        with session_scope(session_factory) as session:
            user = settings_menu.get_or_create_user(
                session, user_id, first_name=first_name, username=username, free_download=free_download
            )
            return DeliveryOptions.from_setting(
                user.settings, user_display=_display_name(user.first_name, user.username)
            )

    def build_youtube_engine(quality: str, progress=None, **overrides) -> YouTubeEngine:
        return YouTubeEngine(
            quality=quality,
            max_download_size=max_download_size,
            progress=progress,
            force_ipv4=force_ipv4,
            cookies_file=youtube_cookies_file,
            po_token=potoken,
            player_client=youtube_player_client,
            js_runtimes=youtube_js_runtimes,
            remote_components=youtube_remote_components,
            registry=registry,
            health_tracker=health_tracker,
            **overrides,
        )

    def make_progress(
        message: Any,
        *,
        user_id: int,
        chat_id: int,
        url: str,
        platform: str,
        quality: str | None = None,
    ) -> MessageProgressReporter:
        def get_failure_buttons(text: str) -> Any:
            hls_kind = _HLS_FAILURE_TEXT_KINDS.get(text)
            if hls_kind is not None and not _hls_retry_is_offered(hls_kind):
                return None
            if is_hopeless_failure(text=text):
                return None
            msg = getattr(progress, "_message", message) if progress is not None else message
            msg_id = getattr(msg, "id", None)
            if msg_id is None:
                msg_id = getattr(message, "id", None)
            if msg_id is None:
                return None
            ctx = retry_store.put(
                user_id=user_id,
                chat_id=chat_id,
                message_id=msg_id,
                url=url,
                platform=platform,
                quality=quality,
            )
            return build_retry_markup(ctx.retry_id)

        progress: MessageProgressReporter | None = None
        progress = MessageProgressReporter(
            message,
            clear_buttons_on_terminal=True,
            get_failure_buttons=get_failure_buttons,
        )
        return progress

    async def _execute_download(
        *,
        job_user_id: int,
        job_chat_id: int,
        job_url: str,
        job_platform: str,
        job_quality: str | None = None,
        message: Any,
        progress: MessageProgressReporter,
        delivery: DeliveryOptions | None = None,
    ) -> None:
        request_started = time.monotonic()

        def _report(exc: BaseException | None, user_text: str) -> None:
            if error_reporter is None:
                return
            error_reporter.report(
                user_id=job_user_id,
                user_display=delivery.user_display if delivery is not None else "",
                chat_id=job_chat_id,
                url=job_url,
                platform=job_platform,
                quality=job_quality,
                kind=classify_kind(exc),
                user_text=user_text,
                exc=exc,
                started_at=request_started,
            )

        # Opened before anything else so log lines written here - including
        # ones from worker threads via executor.run_in_thread, which copies
        # this context - land in the same buffer the _report() above attaches
        # to a failure report. This also includes yt-dlp's own output, via
        # the `logger=` adapter every engine passes
        # (engines.ytdlp_support.YtdlpLoggerAdapter, see executor.py's
        # run_in_thread docstring) - ffmpeg's output is still captured
        # separately as subprocess output, not via a Python logger.
        with request_log_scope(
            user_id=job_user_id, url=job_url, platform=job_platform, max_lines=request_log_max_lines
        ):
            traceback_mark: TracebackMark | None = None
            try:
                if delivery is None:
                    delivery = load_delivery(job_user_id, first_name=None, username=None)
                total_credits = credits_service.get_total_credits(job_user_id)

                if job_platform == "youtube":
                    is_playlist = is_playlist_url(job_url)
                    if is_playlist and math.isfinite(total_credits) and total_credits <= 0:
                        raise CreditsExhaustedException(texts.CREDITS_EXHAUSTED)
                    playlist_limit = (
                        int(total_credits) if is_playlist and math.isfinite(total_credits) else None
                    )
                    engine = build_youtube_engine(
                        job_quality or "720",
                        progress=progress,
                        is_playlist=is_playlist,
                        playlist_item_limit=playlist_limit,
                        subtitles=delivery.subtitles,
                    )
                    media_ref = extract_video_id(job_url) or job_url
                    cache_key = compute_cache_key(
                        media_ref, job_quality or "720", delivery.send_as, delivery.subtitles
                    )
                elif job_platform == "tiktok":
                    engine = TikTokEngine(
                        registry=registry,
                        health_tracker=health_tracker,
                        max_download_size=max_download_size,
                        cookies_file=tiktok_cookies_file,
                        progress=progress,
                    )
                    cache_key = compute_cache_key(job_url, "tiktok", delivery.send_as)
                elif job_platform == "instagram":
                    engine = InstagramEngine(
                        max_download_size=max_download_size,
                        cookies_file=instagram_cookies_file,
                        force_ipv4=force_ipv4,
                        progress=progress,
                    )
                    cache_key = compute_cache_key(
                        extract_instagram_id(job_url) or job_url, "instagram", delivery.send_as
                    )
                elif job_platform == "facebook":
                    engine = FacebookEngine(
                        max_download_size=max_download_size,
                        cookies_file=facebook_cookies_file,
                        force_ipv4=force_ipv4,
                        progress=progress,
                    )
                    cache_key = compute_cache_key(
                        extract_facebook_id(job_url) or job_url, "facebook", delivery.send_as
                    )
                elif job_platform == "reddit":
                    engine = RedditEngine(
                        max_download_size=max_download_size,
                        progress=progress,
                        client_id=reddit_client_id,
                        client_secret=reddit_client_secret,
                        user_agent=reddit_user_agent,
                        max_height=reddit_max_height,
                        force_ipv4=force_ipv4,
                    )
                    try:
                        id_url = await run_in_thread(engine.resolve_share_url, job_url)
                    except RedditDownloadError:
                        # Resolution failure surfaces from engine.download with
                        # the proper user-facing error; the key is irrelevant then.
                        id_url = job_url
                    cache_key = compute_cache_key(
                        extract_reddit_id(id_url) or job_url, "reddit", delivery.send_as
                    )
                elif job_platform == "redgifs":
                    engine = RedGifsEngine(max_download_size=max_download_size, progress=progress)
                    cache_key = compute_cache_key(job_url, "redgifs", delivery.send_as)
                elif job_platform == "x":
                    engine = XEngine(max_download_size=max_download_size, progress=progress)
                    cache_key = compute_cache_key(x_cache_id(job_url) or job_url, "x", delivery.send_as)
                else:  # direct
                    if job_quality and job_quality.startswith("hls-window:"):
                        encoded_range = job_quality.removeprefix("hls-window:")
                        window_seconds = None if encoded_range == "all" else float(encoded_range)
                        engine = _HlsWindowEngine(
                            window_seconds=window_seconds,
                            max_download_size=max_download_size,
                            segment_workers=hls_segment_workers,
                            max_gap_ratio=hls_max_gap_ratio,
                            max_height=hls_max_height,
                            max_playlist_depth=hls_max_playlist_depth,
                            max_playlist_bytes=hls_max_playlist_bytes,
                            max_segments=hls_max_segments,
                        )
                    else:
                        engine = DirectEngine(
                            max_download_size=max_download_size,
                            progress=progress,
                            hls_segment_workers=hls_segment_workers,
                            hls_max_gap_ratio=hls_max_gap_ratio,
                            hls_max_height=hls_max_height,
                            hls_max_playlist_depth=hls_max_playlist_depth,
                            hls_max_playlist_bytes=hls_max_playlist_bytes,
                            hls_max_segments=hls_max_segments,
                        )
                    # A live-window DVR clip is never reusable - a second
                    # request for the same URL/range must always re-download,
                    # never be served (or stored as) a stale recording.
                    cache_key = (
                        None
                        if isinstance(engine, _HlsWindowEngine)
                        else compute_cache_key(job_url, job_quality or "direct", delivery.send_as)
                    )

                uploader = TelethonUploader(
                    client, chat_id=job_chat_id, archive_channel=archive_channel,
                    workers=upload_workers, connections=upload_connections,
                    adaptive=True,
                    on_flood=progress.handle_flood_wait,
                )

                async def on_wait() -> None:
                    if progress is not None:
                        await progress.update(texts.QUEUE_WAIT, is_terminal=False)

                traceback_mark = TracebackMark()
                async with limiter.slot(job_user_id, on_wait=on_wait):
                    await _run_cancellable(
                        active_cancellations,
                        chat_id=job_chat_id,
                        message=message,
                        owner_id=job_user_id,
                        progress=progress,
                        coro=pipeline.run(
                            user_id=job_user_id,
                            url=job_url,
                            engine=engine,
                            uploader=uploader,
                            progress=progress,
                            cache=video_cache_store,
                            cache_key=cache_key,
                            archive_channel=archive_channel,
                            delivery=delivery,
                            audio_only=(job_quality == "audio"),
                            traceback_mark=traceback_mark,
                        ),
                    )
            except (CreditsExhaustedException, BandwidthExhaustedException, UserBlockedException) as exc:
                msg_id = getattr(getattr(progress, "_message", message), "id", None)
                if msg_id is not None:
                    retry_store.remove((job_chat_id, msg_id))
                if progress is not None:
                    await _report_quota_error(
                        progress, exc, user_id=job_user_id, credits_service=credits_service
                    )
            except NotMediaContentError as exc:
                if not page_scan_enabled:
                    if not getattr(progress, "is_terminal_completed", False):
                        await progress.update(str(exc), is_terminal=True)
                    _report(exc, str(exc))
                elif not _page_scan_allowed(job_user_id):
                    if not getattr(progress, "is_terminal_completed", False):
                        await progress.update(texts.PAGE_SCAN_RATE_LIMITED, is_terminal=True)
                else:
                    await progress.update(texts.PAGE_SCAN_SCANNING, is_terminal=False)
                    try:
                        candidates = await run_in_thread(
                            scan_page,
                            job_url,
                            timeout=page_scan_timeout,
                            max_bytes=page_scan_max_bytes,
                            max_candidates=page_scan_max_candidates,
                        )
                    except SSRFBlockedError:
                        await progress.update(texts.UNSUPPORTED_URL, is_terminal=True)
                        candidates = None

                    if candidates is None:
                        pass
                    elif not candidates:
                        await progress.update(str(exc), is_terminal=True)
                        _report(exc, str(exc))
                    else:
                        _sweep_expired_page_scans()
                        msg_id = getattr(getattr(progress, "_message", message), "id", None)
                        if msg_id is None:
                            msg_id = getattr(message, "id", None)
                        if msg_id is None:
                            await progress.update(str(exc), is_terminal=True)
                            _report(exc, str(exc))
                        else:
                            pending_page_scans[(job_chat_id, msg_id)] = _PendingPageScan(
                                job_url, job_user_id, tuple(candidates), time.monotonic()
                            )
                            await progress.update(
                                texts.PAGE_SCAN_HEADER.format(count=len(candidates)),
                                buttons=build_markup(candidates),
                                is_terminal=False,
                            )
            except (
                YouTubeDownloadError,
                TikTokDownloadError,
                InstagramDownloadError,
                FacebookDownloadError,
                RedditDownloadError,
                XDownloadError,
                DownloadTooLargeError,
                UnsupportedUrlError,
                DirectDownloadError,
                HlsUnsupportedError,
                HlsDownloadError,
            ) as exc:
                if not getattr(progress, "is_terminal_completed", False):
                    await progress.update(str(exc), is_terminal=True)
                _report(exc, str(exc))
            except FLOOD_WAIT_ERRORS as exc:
                wait_seconds = get_flood_wait_seconds(exc)
                logger.warning(
                    "Download aborted due to %s (%ss) for url=%s", type(exc).__name__, wait_seconds, job_url
                )
                if not getattr(progress, "is_terminal_completed", False):
                    await progress.update(texts.FLOOD_WAIT_FAILED, is_terminal=True)
                _report(exc, texts.FLOOD_WAIT_FAILED)
            except TimeoutError as exc:
                timeout_text = texts.resolve(texts.REQUEST_TIMEOUT_EXCEEDED, variant_key_for(progress))
                if not getattr(progress, "is_terminal_completed", False):
                    try:
                        await progress.update(timeout_text, is_terminal=True)
                    except Exception:
                        logger.debug("Failed to update progress on timeout", exc_info=True)
                _report(exc, timeout_text)
            except Exception as exc:
                if traceback_mark is not None and traceback_mark.logged:
                    # pipeline.run() already logged this one with a traceback -
                    # a second logger.exception here would just be the same
                    # traceback twice. A short WARNING keeps the user/url visible
                    # without the duplicate noise.
                    logger.warning("Download failed for user=%s url=%s", job_user_id, job_url)
                else:
                    logger.exception("Download failed for user=%s url=%s", job_user_id, job_url)
                failed_text = texts.resolve(texts.DOWNLOAD_FAILED, variant_key_for(progress))
                if not getattr(progress, "is_terminal_completed", False):
                    try:
                        await progress.update(failed_text, is_terminal=True)
                    except Exception:
                        logger.debug("Failed to update progress on general failure", exc_info=True)
                _report(exc, failed_text)

    @client.on(events.NewMessage(pattern="/start"))
    async def start_handler(event: events.NewMessage.Event) -> None:
        first_name, username = _sender_info(event)
        with session_scope(session_factory) as session:
            settings_menu.get_or_create_user(
                session, event.sender_id, first_name=first_name, username=username, free_download=free_download
            )
        await call_with_flood_retry(event.respond, texts.START, link_preview=False)

    @client.on(events.NewMessage(pattern="/help"))
    async def help_handler(event: events.NewMessage.Event) -> None:
        await call_with_flood_retry(
            event.respond,
            texts.HELP,
            link_preview=False,
            buttons=[[Button.url(texts.CONTACT_BUTTON, texts.CONTACT_URL)]],
        )

    @client.on(events.NewMessage(pattern="/about"))
    async def about_handler(event: events.NewMessage.Event) -> None:
        await call_with_flood_retry(event.respond, texts.ABOUT)

    @client.on(events.NewMessage(pattern="/ping"))
    async def ping_handler(event: events.NewMessage.Event) -> None:
        start = time.monotonic()
        message = await call_with_flood_retry(event.respond, texts.PING_MESSAGE)
        elapsed_ms = max(1, round((time.monotonic() - start) * 1000))
        ping_text = texts.pick(texts.PING_RESULT_VARIANTS, variant_key_for(message)).format(ms=elapsed_ms)
        await call_with_flood_retry(message.edit, ping_text)

    @client.on(events.NewMessage(pattern="/settings"))
    async def settings_handler(event: events.NewMessage.Event) -> None:
        first_name, username = _sender_info(event)
        with session_scope(session_factory) as session:
            user = settings_menu.get_or_create_user(
                session, event.sender_id, first_name=first_name, username=username, free_download=free_download
            )
            buttons = settings_menu.build_settings_buttons(user.settings)
            text = settings_text(event.sender_id, user.settings)
        await call_with_flood_retry(event.respond, text, buttons=buttons)

    @client.on(events.CallbackQuery(pattern=rb"^toggle_"))
    async def toggle_handler(event: events.CallbackQuery.Event) -> None:
        toggle_key = decode(event.data)[0]
        with session_scope(session_factory) as session:
            user = settings_menu.get_or_create_user(
                session, event.sender_id, first_name=None, username=None, free_download=free_download
            )
            answer = settings_menu.apply_toggle(user.settings, toggle_key)
            buttons = settings_menu.build_settings_buttons(user.settings)
            text = settings_text(event.sender_id, user.settings)
        # The old bot popped an alert for the title-length toggle since its
        # answer text explains a behavior change (separate message/Telegraph
        # link), not just a value flip - a toast is easy to miss for that.
        alert = toggle_key == settings_menu.TOGGLE_TITLE_LEN
        await _safe_answer_callback(event, answer, alert=alert)
        try:
            await call_with_flood_retry(event.edit, text, buttons=buttons)
        except MessageNotModifiedError:
            pass  # content unchanged (e.g. same toggle value) - nothing to surface

    @client.on(events.CallbackQuery(pattern=rb"^ytq:"))
    async def quality_pick_handler(event: events.CallbackQuery.Event) -> None:
        handler_started = time.monotonic()
        parts = decode(event.data)
        if len(parts) != 3 or parts[0] != "ytq":
            await _safe_answer_callback(event)
            return

        quality = parts[1]
        url_hash = parts[2]
        url = quality_store.get(url_hash)
        if not url:
            await _safe_answer_callback(event, texts.YOUTUBE_LINK_EXPIRED, alert=True)
            return

        progress: MessageProgressReporter | None = None
        delivery: DeliveryOptions | None = None
        # Opened here, not just inside _execute_download, so a failure in this
        # handler's own setup (before _execute_download is even reached) can
        # still be reported with real log lines instead of "no log available".
        with request_log_scope(
            user_id=event.sender_id, url=url, platform="youtube", max_lines=request_log_max_lines
        ):
            try:
                delivery = load_delivery(event.sender_id, first_name=None, username=None)

                # Edit the menu message itself into the progress message (one message
                # per download, no new one), and confirm with a short toast.
                quality_name = texts.QUALITY_NAMES.get(quality, quality)
                if quality == "audio":
                    toast = texts.QUALITY_TOAST_AUDIO
                    status_text = texts.DOWNLOADING_AUDIO
                else:
                    toast = texts.QUALITY_TOAST.format(name=quality_name)
                    status_text = texts.DOWNLOADING_QUALITY.format(name=quality_name)
                await _safe_answer_callback(event, toast)

                menu_deadline = time.monotonic() + MENU_STATUS_TIMEOUT_SECONDS
                message = None
                rem = max(0.0, menu_deadline - time.monotonic())
                try:
                    message = await call_with_flood_retry(
                        event.edit,
                        status_text,
                        buttons=_cancel_markup(),
                        max_wait_seconds=rem,
                        max_total_wait_seconds=rem,
                    )
                except MessageNotModifiedError:
                    try:
                        rem = max(0.0, menu_deadline - time.monotonic())
                        message = await call_with_flood_retry(
                            event.get_message, max_wait_seconds=rem, max_total_wait_seconds=rem
                        )
                    except (RPCError, ConnectionError, TimeoutError, OSError):
                        logger.debug("Failed to fetch message on MessageNotModifiedError", exc_info=True)
                        message = getattr(event, "message", None)
                except (RPCError, ConnectionError, TimeoutError, OSError):
                    logger.debug("Failed to edit the quality menu message", exc_info=True)
                if message is None:
                    rem = max(0.0, menu_deadline - time.monotonic())
                    if rem > 0:
                        try:
                            message = await call_with_flood_retry(
                                event.respond,
                                status_text,
                                buttons=_cancel_markup(),
                                max_wait_seconds=rem,
                                max_total_wait_seconds=rem,
                            )
                        except Exception:
                            logger.debug("Failed to send new status message after edit failure", exc_info=True)
                            message = getattr(event, "message", None) or event
                    else:
                        message = getattr(event, "message", None) or event
                progress = make_progress(
                    message,
                    user_id=event.sender_id,
                    chat_id=event.chat_id,
                    url=url,
                    platform="youtube",
                    quality=quality,
                )
                await _execute_download(
                    job_user_id=event.sender_id,
                    job_chat_id=event.chat_id,
                    job_url=url,
                    job_platform="youtube",
                    job_quality=quality,
                    message=message,
                    progress=progress,
                    delivery=delivery,
                )
            except Exception as exc:
                logger.exception("Early failure in quality pick for url=%s", url)
                failed_text = texts.resolve(texts.DOWNLOAD_FAILED, variant_key_for(progress or event))
                if progress is not None:
                    if not getattr(progress, "is_terminal_completed", False):
                        try:
                            await progress.update(failed_text, is_terminal=True)
                        except Exception:
                            logger.debug("Failed to update progress on general failure", exc_info=True)
                else:
                    await _safe_answer_callback(event, failed_text, alert=True)
                    try:
                        await call_with_flood_retry(event.edit, failed_text, buttons=None)
                    except (RPCError, ConnectionError, TimeoutError, OSError):
                        try:
                            await call_with_flood_retry(event.respond, failed_text)
                        except (RPCError, ConnectionError, TimeoutError, OSError):
                            logger.debug(
                                "Failed to report error after early failure in quality pick", exc_info=True
                            )
                # Reported last, after every attempt to notify the user above
                # has already run (succeeded or not) - report() only ever
                # schedules a background task, so calling it earlier would
                # let that task reach Telegram before the user's own message
                # does (reproduced with event.respond raising ConnectionError).
                if error_reporter is not None:
                    error_reporter.report(
                        user_id=event.sender_id,
                        user_display=delivery.user_display if delivery is not None else "",
                        chat_id=event.chat_id,
                        url=url,
                        platform="youtube",
                        quality=quality,
                        kind=classify_kind(exc),
                        user_text=failed_text,
                        exc=exc,
                        started_at=handler_started,
                    )

    @client.on(events.CallbackQuery(pattern=rb"^cancel$"))
    async def cancel_handler(event: events.CallbackQuery.Event) -> None:
        active = active_cancellations.get((event.chat_id, event.message_id))
        if active is None:
            await _safe_answer_callback(event, texts.CANCEL_NOT_ACTIVE, alert=True)
            return
        if active.owner_id != event.sender_id:
            await _safe_answer_callback(event, texts.CANCEL_NOT_OWNER, alert=True)
            return
        active.task.cancel()
        await _safe_answer_callback(event, texts.CANCEL_TOAST)
        if not active.progress.is_terminal_completed:
            try:
                await active.progress.update(texts.REQUEST_CANCELLED, is_terminal=True)
            except Exception:
                logger.debug("Failed to update progress on cancel button press", exc_info=True)

    @client.on(events.CallbackQuery(pattern=rb"^hlsc:"))
    async def hls_confirmation_handler(event: events.CallbackQuery.Event) -> None:
        key = (event.chat_id, event.message_id)
        _sweep_expired_hls_confirmations(except_key=key)
        pending = pending_hls_confirmations.get(key)
        if pending is None:
            await _safe_answer_callback(event, texts.HLS_CONFIRM_EXPIRED_TOAST, alert=True)
            return
        if pending.owner_id != event.sender_id:
            await _safe_answer_callback(event, texts.HLS_CONFIRM_NOT_OWNER, alert=True)
            return
        if time.monotonic() - pending.created_at > hls_confirm_ttl_seconds:
            pending_hls_confirmations.pop(key, None)
            await _safe_answer_callback(event, texts.HLS_CONFIRM_EXPIRED_TOAST, alert=True)
            await call_with_flood_retry(event.edit, texts.HLS_CONFIRM_EXPIRED, buttons=None)
            return

        parts = decode(event.data)
        choice = parts[1] if len(parts) == 2 else ""
        if choice == "cancel":
            pending_hls_confirmations.pop(key, None)
            await _safe_answer_callback(event)
            await call_with_flood_retry(event.edit, texts.HLS_CONFIRM_CANCELLED, buttons=None)
            return
        if choice not in {"all", "600", "1800"}:
            await _safe_answer_callback(event, texts.HLS_CONFIRM_EXPIRED_TOAST, alert=True)
            return

        pending_hls_confirmations.pop(key, None)
        await _safe_answer_callback(event)
        message = await call_with_flood_retry(
            event.edit, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
        )
        job_quality = f"hls-window:{choice}"
        progress = make_progress(
            message,
            user_id=pending.owner_id,
            chat_id=event.chat_id,
            url=pending.url,
            platform="direct",
            quality=job_quality,
        )
        await _execute_download(
            job_user_id=pending.owner_id,
            job_chat_id=event.chat_id,
            job_url=pending.url,
            job_platform="direct",
            job_quality=job_quality,
            message=message,
            progress=progress,
        )

    @client.on(events.CallbackQuery(pattern=rb"^ps:"))
    async def page_scan_pick_handler(event: events.CallbackQuery.Event) -> None:
        index = parse_selection(event.data)
        if index is None:
            await _safe_answer_callback(event)
            return

        key = (event.chat_id, event.message_id)
        _sweep_expired_page_scans(except_key=key)
        pending = pending_page_scans.get(key)
        if pending is None:
            await _safe_answer_callback(event, texts.PAGE_SCAN_EXPIRED, alert=True)
            return
        if pending.owner_id != event.sender_id:
            await _safe_answer_callback(event, texts.PAGE_SCAN_NOT_OWNER, alert=True)
            return
        if time.monotonic() - pending.created_at > page_scan_ttl_seconds:
            pending_page_scans.pop(key, None)
            await _safe_answer_callback(event, texts.PAGE_SCAN_EXPIRED, alert=True)
            return
        if not (1 <= index <= len(pending.candidates)):
            pending_page_scans.pop(key, None)
            await _safe_answer_callback(event, texts.PAGE_SCAN_EXPIRED, alert=True)
            return

        candidate = pending.candidates[index - 1]
        pending_page_scans.pop(key, None)
        await _safe_answer_callback(event)

        with request_log_scope(
            user_id=event.sender_id, url=candidate.url, platform="direct", max_lines=request_log_max_lines
        ):
            message = await call_with_flood_retry(
                event.edit, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
            )
            progress = make_progress(
                message,
                user_id=event.sender_id,
                chat_id=event.chat_id,
                url=candidate.url,
                platform="direct",
            )
            await _execute_download(
                job_user_id=event.sender_id,
                job_chat_id=event.chat_id,
                job_url=candidate.url,
                job_platform="direct",
                message=message,
                progress=progress,
            )

    @client.on(events.CallbackQuery(pattern=rb"^retry(:|$)"))
    async def retry_handler(event: events.CallbackQuery.Event) -> None:
        handler_started = time.monotonic()
        if getattr(event, "is_private", None) is False:
            return

        parts = decode(event.data)
        retry_id = parts[1] if len(parts) > 1 else None
        retry_ctx = retry_store.get(retry_id) if retry_id else None
        if retry_ctx is None:
            msg_id = getattr(event, "message_id", None) or getattr(getattr(event, "message", None), "id", None)
            if msg_id is not None:
                retry_ctx = retry_store.get((event.chat_id, msg_id))

        if retry_ctx is None:
            await _safe_answer_callback(event, texts.RETRY_NOT_AVAILABLE, alert=True)
            return

        if retry_ctx.user_id != event.sender_id:
            await _safe_answer_callback(event, texts.RETRY_NOT_OWNER, alert=True)
            return

        if retry_ctx.is_running:
            await _safe_answer_callback(event, texts.RETRY_ALREADY_RUNNING, alert=True)
            return

        retry_ctx.is_running = True
        # Opened here (not just inside _execute_download) so a failure in
        # this setup step - before _execute_download is ever reached - can
        # still be reported with real log lines instead of "no log available".
        with request_log_scope(
            user_id=retry_ctx.user_id,
            url=retry_ctx.url,
            platform=retry_ctx.platform,
            max_lines=request_log_max_lines,
        ):
            try:
                await _safe_answer_callback(event)

                message = None
                try:
                    message = await call_with_flood_retry(
                        event.edit, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
                    )
                except MessageNotModifiedError:
                    try:
                        message = await call_with_flood_retry(event.get_message)
                    except (RPCError, ConnectionError, TimeoutError, OSError):
                        message = getattr(event, "message", None)
                except (RPCError, ConnectionError, TimeoutError, OSError):
                    logger.debug("Failed to edit failure message on retry", exc_info=True)

                if message is None:
                    try:
                        await call_with_flood_retry(event.edit, buttons=None)
                    except (RPCError, ConnectionError, TimeoutError, OSError):
                        logger.debug("Failed to remove buttons on retry message", exc_info=True)
                    try:
                        message = await call_with_flood_retry(
                            event.respond, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
                        )
                    except (RPCError, ConnectionError, TimeoutError, OSError):
                        logger.debug("Failed to send replacement status message on retry", exc_info=True)
                        message = getattr(event, "message", None) or event

                old_id = retry_ctx.retry_id
                old_url = retry_ctx.url
                old_platform = retry_ctx.platform
                old_quality = retry_ctx.quality
                old_user_id = retry_ctx.user_id
                old_chat_id = retry_ctx.chat_id

                progress = make_progress(
                    message,
                    user_id=old_user_id,
                    chat_id=old_chat_id,
                    url=old_url,
                    platform=old_platform,
                    quality=old_quality,
                )
            except Exception as exc:
                # Anything failing before the download itself starts (message
                # edit/respond, progress setup) must not leave is_running stuck:
                # with no _execute_download call, nothing will ever reach the
                # finally below to clear it, and the button would report "already
                # running" for up to the store's TTL. The retry context itself is
                # kept (not removed) so the same button works on a second click.
                logger.exception(
                    "Early failure in retry handler before download started for retry_id=%s", retry_id
                )
                retry_ctx.is_running = False
                # Reported last - there is no further user-facing attempt in
                # this branch (the message edit/respond above already failed,
                # which is why we're here), but report() is still kept at the
                # very end on principle: it only ever schedules a background
                # task and must never run ahead of whatever this branch still
                # has left to do.
                if error_reporter is not None:
                    first_name, username = _sender_info(event)
                    error_reporter.report(
                        user_id=retry_ctx.user_id,
                        user_display=_display_name(first_name, username),
                        chat_id=retry_ctx.chat_id,
                        url=retry_ctx.url,
                        platform=retry_ctx.platform,
                        quality=retry_ctx.quality,
                        kind=classify_kind(exc),
                        user_text=texts.resolve(texts.DOWNLOAD_FAILED, variant_key_for(event)),
                        exc=exc,
                        started_at=handler_started,
                    )
                return

        try:
            await _execute_download(
                job_user_id=old_user_id,
                job_chat_id=old_chat_id,
                job_url=old_url,
                job_platform=old_platform,
                job_quality=old_quality,
                message=message,
                progress=progress,
            )
        finally:
            retry_store.remove(old_id)

    # Private chats only, like the old bot: a link posted in a group is ignored.
    @client.on(events.NewMessage(func=lambda e: bool(getattr(e, "is_private", False))))
    async def url_handler(event: events.NewMessage.Event) -> None:
        handler_started = time.monotonic()
        raw_text = event.raw_text or ""
        if raw_text.startswith("/"):
            return
        scheme_match = re.match(r"^([a-zA-Z0-9+.-]+)://", raw_text.strip())
        if scheme_match and scheme_match.group(1).lower() not in ("http", "https"):
            await call_with_flood_retry(
                event.respond, texts.resolve(texts.UNSUPPORTED_URL, variant_key_for(event))
            )
            return
        match = URL_RE.search(raw_text)
        if not match:
            return
        url = match.group(0)

        progress: MessageProgressReporter | None = None
        delivery: DeliveryOptions | None = None
        # Opened here, not just inside _execute_download, so a failure in
        # this handler's own setup (before _execute_download is reached, or
        # the routing branch below picked) can still be reported with real
        # log lines instead of "no log available".
        with request_log_scope(
            user_id=event.sender_id, url=url, platform=_infer_platform(url), max_lines=request_log_max_lines
        ):
            try:
                first_name, username = _sender_info(event)
                delivery = load_delivery(event.sender_id, first_name=first_name, username=username)

                if _host_matches(url, YOUTUBE_HOSTS):
                    url_hash = quality_store.put(url)
                    probe_engine = build_youtube_engine("720")
                    title, duration = await fetch_title_duration(
                        url, opts=probe_engine.info_opts(url), timeout=MENU_LOOKUP_TIMEOUT_SECONDS
                    )
                    await call_with_flood_retry(
                        event.respond,
                        texts.YOUTUBE_QUALITY_SELECT.format(
                            title=(title or "סרטון יוטיוב").translate(_MARKDOWN_SPECIALS),
                            duration=duration or "לא ידוע",
                        ),
                        buttons=build_quality_markup(url_hash, default=delivery.default_quality),
                    )
                    return
                if _host_matches(url, TIKTOK_HOSTS):
                    message = await call_with_flood_retry(
                        event.respond, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
                    )
                    progress = make_progress(
                        message,
                        user_id=event.sender_id,
                        chat_id=event.chat_id,
                        url=url,
                        platform="tiktok",
                    )
                    await _execute_download(
                        job_user_id=event.sender_id,
                        job_chat_id=event.chat_id,
                        job_url=url,
                        job_platform="tiktok",
                        message=message,
                        progress=progress,
                    )
                    return
                if _host_matches(url, INSTAGRAM_HOSTS):
                    if not matches_instagram_url(url):
                        await call_with_flood_retry(
                            event.respond, texts.resolve(texts.UNSUPPORTED_URL, variant_key_for(event))
                        )
                        return

                    message = await call_with_flood_retry(
                        event.respond, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
                    )
                    progress = make_progress(
                        message,
                        user_id=event.sender_id,
                        chat_id=event.chat_id,
                        url=url,
                        platform="instagram",
                    )
                    await _execute_download(
                        job_user_id=event.sender_id,
                        job_chat_id=event.chat_id,
                        job_url=url,
                        job_platform="instagram",
                        message=message,
                        progress=progress,
                    )
                    return
                if _host_matches(url, FACEBOOK_HOSTS):
                    if not matches_facebook_url(url):
                        await call_with_flood_retry(
                            event.respond, texts.resolve(texts.UNSUPPORTED_URL, variant_key_for(event))
                        )
                        return

                    message = await call_with_flood_retry(
                        event.respond, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
                    )
                    progress = make_progress(
                        message,
                        user_id=event.sender_id,
                        chat_id=event.chat_id,
                        url=url,
                        platform="facebook",
                    )
                    await _execute_download(
                        job_user_id=event.sender_id,
                        job_chat_id=event.chat_id,
                        job_url=url,
                        job_platform="facebook",
                        message=message,
                        progress=progress,
                    )
                    return
                if _host_matches(url, REDDIT_HOSTS) and matches_reddit_url(url):
                    message = await call_with_flood_retry(
                        event.respond, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
                    )
                    progress = make_progress(
                        message,
                        user_id=event.sender_id,
                        chat_id=event.chat_id,
                        url=url,
                        platform="reddit",
                    )
                    await _execute_download(
                        job_user_id=event.sender_id,
                        job_chat_id=event.chat_id,
                        job_url=url,
                        job_platform="reddit",
                        message=message,
                        progress=progress,
                    )
                    return

                if _host_matches(url, REDGIFS_HOSTS) and matches_redgifs_url(url):
                    message = await call_with_flood_retry(
                        event.respond, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
                    )
                    progress = make_progress(
                        message,
                        user_id=event.sender_id,
                        chat_id=event.chat_id,
                        url=url,
                        platform="redgifs",
                    )
                    await _execute_download(
                        job_user_id=event.sender_id,
                        job_chat_id=event.chat_id,
                        job_url=url,
                        job_platform="redgifs",
                        message=message,
                        progress=progress,
                    )
                    return

                if _host_matches(url, X_HOSTS) and matches_x_url(url):
                    message = await call_with_flood_retry(
                        event.respond, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
                    )
                    progress = make_progress(
                        message,
                        user_id=event.sender_id,
                        chat_id=event.chat_id,
                        url=url,
                        platform="x",
                    )
                    await _execute_download(
                        job_user_id=event.sender_id,
                        job_chat_id=event.chat_id,
                        job_url=url,
                        job_platform="x",
                        message=message,
                        progress=progress,
                    )
                    return

                if not direct_engine.matches(url):
                    await call_with_flood_retry(
                        event.respond, texts.resolve(texts.UNSUPPORTED_URL, variant_key_for(event))
                    )
                    return

                # Extension alone misses a live playlist served with the HLS
                # MIME type, or with no extension at all - `probe_hls_signal`
                # catches those via a cheap HEAD/body-signature check before
                # falling through to an unconfirmed direct download. A
                # finite VOD playlist still reaches here (whatever its
                # extension), but `analyze_hls_window` below rejects it with
                # kind="malformed" ("not a live window"), which is handled by
                # falling straight through to the ordinary direct-download
                # path with no confirmation prompt.
                is_hls_candidate = urlparse(url).path.lower().endswith(".m3u8")
                if not is_hls_candidate:
                    is_hls_candidate = await run_in_thread(probe_hls_signal, url)
                if is_hls_candidate:
                    _sweep_expired_hls_confirmations()
                    try:
                        analysis = await run_in_thread(
                            analyze_hls_window,
                            url,
                            sample_requests=hls_window_sample_requests,
                            max_height=hls_max_height,
                            max_playlist_depth=hls_max_playlist_depth,
                            max_playlist_bytes=hls_max_playlist_bytes,
                            max_segments=hls_max_segments,
                        )
                    except HlsUnsupportedError as exc:
                        if exc.kind == "window_too_short":
                            await call_with_flood_retry(event.respond, texts.HLS_WINDOW_TOO_SHORT)
                            return
                        if exc.kind != "malformed":
                            await call_with_flood_retry(
                                event.respond, texts.hls_failure_text(exc.kind)
                            )
                            return
                    else:
                        estimated_bytes = analysis.estimated_bytes
                        if estimated_bytes is None:
                            size_text = "הגודל לא ידוע"
                            credits_text = "הקרדיטים לא ידועים"
                        else:
                            size_text = f"~{round(estimated_bytes / BYTES_PER_MB)}MB"
                            credits = credits_for_sizes([estimated_bytes], mb_per_credit)
                            credits_text = f"~{credits} קרדיטים"
                        size_warning = (
                            texts.HLS_CONFIRM_SIZE_WARNING
                            if estimated_bytes is not None and estimated_bytes > max_download_size
                            else ""
                        )
                        confirmation_text = texts.HLS_CONFIRM_PROMPT.format(
                            duration=_format_duration(analysis.window_duration),
                            segments=analysis.segment_count,
                            quality=_hls_quality(analysis),
                            size=size_text,
                            credits=credits_text,
                            size_warning=size_warning,
                        )
                        confirmation = await call_with_flood_retry(
                            event.respond,
                            confirmation_text,
                            buttons=_hls_confirmation_markup(analysis),
                        )
                        confirmation_id = getattr(confirmation, "id", None)
                        if confirmation_id is not None:
                            pending_hls_confirmations[(event.chat_id, confirmation_id)] = (
                                _PendingHlsConfirmation(
                                    url=url,
                                    owner_id=event.sender_id,
                                    analysis=analysis,
                                    created_at=time.monotonic(),
                                )
                            )
                        return

                message = await call_with_flood_retry(
                    event.respond, texts.DOWNLOAD_STARTED, buttons=_cancel_markup()
                )
                progress = make_progress(
                    message,
                    user_id=event.sender_id,
                    chat_id=event.chat_id,
                    url=url,
                    platform="direct",
                )
                await _execute_download(
                    job_user_id=event.sender_id,
                    job_chat_id=event.chat_id,
                    job_url=url,
                    job_platform="direct",
                    message=message,
                    progress=progress,
                )
            except Exception as exc:
                logger.exception("Handler failed for url=%s", url)
                failed_text = texts.resolve(texts.DOWNLOAD_FAILED, variant_key_for(progress or event))
                if progress is not None:
                    if not getattr(progress, "is_terminal_completed", False):
                        try:
                            await progress.update(failed_text, is_terminal=True)
                        except Exception:
                            logger.debug("Failed to update progress on general handler failure", exc_info=True)
                else:
                    try:
                        await call_with_flood_retry(event.respond, failed_text)
                    except Exception:
                        logger.debug("Failed to send error response on handler failure", exc_info=True)
                # Reported last, after every attempt to notify the user above
                # has already run (succeeded or not) - report() only ever
                # schedules a background task, so calling it earlier would
                # let that task reach Telegram before the user's own message
                # does (reproduced with event.respond raising ConnectionError).
                if error_reporter is not None:
                    error_reporter.report(
                        user_id=event.sender_id,
                        user_display=delivery.user_display if delivery is not None else "",
                        chat_id=event.chat_id,
                        url=url,
                        platform=_infer_platform(url),
                        quality=None,
                        kind=classify_kind(exc),
                        user_text=failed_text,
                        exc=exc,
                        started_at=handler_started,
                    )
                    credits_service.use_quota_dynamic(event.sender_id, [1])  # MUTATION-TEST-ONLY
