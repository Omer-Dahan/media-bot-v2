"""Application entrypoint wiring: config -> logging -> DB -> Telethon client.

Importing this module does nothing. Only calling main() starts the bot, and
main() is only invoked from the `if __name__ == "__main__":` guard below -
never at import time, so this file is safe to import from tests.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

from telethon import TelegramClient

from media_bot_v2.cache.video_cache import VideoCacheStore
from media_bot_v2.config import load_settings
from media_bot_v2.credits.service import CreditsService
from media_bot_v2.db.session import build_session_factory
from media_bot_v2.engines.youtube import check_js_runtime
from media_bot_v2.executor import init_thread_pool, shutdown_thread_pool
from media_bot_v2.logging_setup import configure_logging
from media_bot_v2.pipeline import DownloadPipeline
from media_bot_v2.providers.health import ProviderHealthTracker
from media_bot_v2.providers.registry import build_provider_registry
from media_bot_v2.queue.limiter import ConcurrencyLimiter
from media_bot_v2.telegram.client import build_client
from media_bot_v2.telegram.error_report import ErrorReporter
from media_bot_v2.telegram.flood_wait import FLOOD_WAIT_ERRORS, get_flood_wait_seconds
from media_bot_v2.telegram.parallel_upload import init_upload_concurrency_limit
from media_bot_v2.telegram.router import register_handlers

logger = logging.getLogger(__name__)


def start_client_with_flood_retry(
    client: TelegramClient,
    *,
    bot_token: str,
    max_retries: int = 3,
    max_wait_seconds: float = 60.0,
    sleeper: Callable[[float], None] = time.sleep,
) -> None:
    """Start the Telethon client, retrying gracefully if Telegram returns a flood wait on startup."""
    attempts = 0
    while True:
        try:
            client.start(bot_token=bot_token)
            return
        except FLOOD_WAIT_ERRORS as exc:
            attempts += 1
            wait_seconds = get_flood_wait_seconds(exc)
            if attempts > max_retries or wait_seconds > max_wait_seconds:
                logger.error(
                    "Telegram flood wait on startup (%s: %ss, attempt %d/%d) exceeded limits; aborting",
                    type(exc).__name__,
                    wait_seconds,
                    attempts,
                    max_retries,
                )
                raise
            logger.warning(
                "Telegram flood wait on startup (%s: %ss, attempt %d/%d); sleeping %ss before retry",
                type(exc).__name__,
                wait_seconds,
                attempts,
                max_retries,
                wait_seconds,
            )
            sleeper(wait_seconds)


def log_archive_channel(archive_channel: int | str | None) -> None:
    """Startup-time visibility into what `ARCHIVE_CHANNEL` resolved to - a
    misconfigured or missing archive channel otherwise only ever surfaces as
    a "Archive copy failed" warning deep in per-download logs, one per
    request, long after the operator could have noticed at boot."""
    if archive_channel is None:
        logger.warning(
            "ARCHIVE_CHANNEL is not configured; archive copy and the v2 cache will be skipped for every download"
        )
    else:
        logger.info(
            "Archive channel configured: %r (%s)",
            archive_channel,
            "numeric ID" if isinstance(archive_channel, int) else "username",
        )


def main() -> None:
    # Safe-by-default file/directory creation for the whole process, before
    # anything downloads, converts, or splits a single byte: every file this
    # process creates from here on becomes 0600 and every directory 0700
    # (0666/0777 requested-mode defaults, masked by this umask), with no
    # group/other access and - for a creator that only ever requests 0666 -
    # no execute bit either. See media_bot_v2/engines/permissions.py for the
    # explicit chmod backstop this does not by itself guarantee (a creator
    # that explicitly requests an executable mode keeps its owner-execute
    # bit even under this umask).
    os.umask(0o077)
    settings = load_settings()
    configure_logging(
        settings.log_file,
        settings.log_max_bytes,
        settings.log_backup_count,
        log_to_console=settings.log_to_console,
    )
    check_js_runtime()
    log_archive_channel(settings.archive_channel)

    # The real ceiling for download/convert/probe/split/upload-read work -
    # see media_bot_v2/executor.py's module docstring. Created once here and
    # shut down in the finally below; every to_thread call in the pipeline
    # goes through it instead of asyncio's default executor.
    init_thread_pool(settings.thread_pool_size)
    logger.info("Thread pool initialized with THREAD_POOL_SIZE=%d", settings.thread_pool_size)
    init_upload_concurrency_limit(settings.upload_concurrency_limit)
    logger.info(
        "Upload concurrency ceiling initialized with UPLOAD_CONCURRENCY_LIMIT=%d",
        settings.upload_concurrency_limit,
    )

    session_factory = build_session_factory(settings.db_dsn)
    credits_service = CreditsService(
        session_factory,
        enable_vip=settings.enable_vip,
        owner_ids=settings.owner_ids,
        free_weekly_bytes=settings.free_weekly_bytes,
        mb_per_credit=settings.mb_per_credit,
    )
    pipeline = DownloadPipeline(
        credits_service=credits_service,
        download_dir=Path(settings.download_dir),
        request_timeout=settings.request_timeout,
        download_timeout=settings.request_timeout,
        upload_timeout=settings.upload_timeout,
        convert_timeout=settings.convert_timeout,
    )
    limiter = ConcurrencyLimiter(
        global_limit=settings.workers,
        per_user_limit=settings.user_workers,
    )
    video_cache_store = VideoCacheStore(session_factory)
    health_tracker = ProviderHealthTracker(
        session_factory,
        failure_threshold=settings.provider_failure_threshold,
        cooldown_seconds=settings.provider_cooldown_seconds,
    )
    registry = build_provider_registry(settings)

    client = build_client(settings, session_name=settings.session_name)
    error_reporter = ErrorReporter(
        client,
        settings.error_report_channel or settings.archive_channel,
        enabled=settings.error_reports_enabled,
        skip_kinds=frozenset(settings.parsed_error_report_skip),
        dedup_seconds=settings.error_report_dedup_seconds,
        max_per_minute=settings.error_report_max_per_minute,
    )
    register_handlers(
        client,
        session_factory=session_factory,
        credits_service=credits_service,
        free_download=settings.weekly_credits,
        pipeline=pipeline,
        archive_channel=settings.archive_channel,
        owner_ids=settings.owner_ids,
        uv_bin=settings.uv_bin,
        upload_workers=settings.upload_workers,
        upload_connections=settings.upload_connections,
        max_download_size=settings.max_download_size,
        mb_per_credit=settings.mb_per_credit,
        hls_segment_workers=settings.hls_segment_workers,
        hls_max_gap_ratio=settings.hls_max_gap_ratio,
        hls_window_sample_requests=settings.hls_window_sample_requests,
        hls_confirm_ttl_seconds=settings.hls_confirm_ttl_seconds,
        hls_max_height=settings.hls_max_height,
        hls_max_playlist_depth=settings.hls_max_playlist_depth,
        hls_max_playlist_bytes=settings.hls_max_playlist_bytes,
        hls_max_segments=settings.hls_max_segments,
        limiter=limiter,
        force_ipv4=settings.force_ipv4,
        youtube_cookies_file=settings.youtube_cookies_file,
        potoken=settings.potoken,
        video_cache_store=video_cache_store,
        youtube_player_client=settings.youtube_player_client,
        youtube_js_runtimes=settings.youtube_js_runtimes,
        youtube_remote_components=settings.youtube_remote_components,
        health_tracker=health_tracker,
        registry=registry,
        tiktok_cookies_file=settings.tiktok_cookies_file,
        instagram_cookies_file=settings.instagram_cookies_file,
        facebook_cookies_file=settings.facebook_cookies_file,
        reddit_client_id=settings.reddit_client_id,
        reddit_client_secret=settings.reddit_client_secret,
        reddit_user_agent=settings.reddit_user_agent,
        reddit_max_height=settings.reddit_max_height,
        error_reporter=error_reporter,
        request_log_max_lines=settings.request_log_max_lines,
        page_scan_enabled=settings.page_scan_enabled,
        page_scan_timeout=settings.page_scan_timeout,
        page_scan_max_bytes=settings.page_scan_max_bytes,
        page_scan_max_candidates=settings.page_scan_max_candidates,
        page_scan_ttl_seconds=settings.page_scan_ttl_seconds,
        page_scan_max_per_hour=settings.page_scan_max_per_hour,
    )

    logger.info("Starting media-bot-v2")
    try:
        start_client_with_flood_retry(client, bot_token=settings.bot_token)
        client.run_until_disconnected()
    finally:
        shutdown_thread_pool()


if __name__ == "__main__":
    main()
