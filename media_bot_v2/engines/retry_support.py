"""Retry helpers shared by the yt-dlp based engines (YouTube, Instagram, Facebook)."""

from __future__ import annotations

import logging
import time


def log_retry(
    logger: logging.Logger,
    platform: str,
    attempt: int,
    max_retries: int,
    url: str,
    message: str,
) -> None:
    logger.warning(
        "Retrying %s download (attempt %s/%s) for %s: %s",
        platform,
        attempt + 1,
        max_retries,
        url,
        message,
    )


def log_and_backoff(
    logger: logging.Logger,
    platform: str,
    attempt: int,
    max_retries: int,
    url: str,
    message: str,
    max_delay: int = 4,
) -> None:
    """Log the retry, then sleep with exponential backoff capped at max_delay seconds."""
    log_retry(logger, platform, attempt, max_retries, url, message)
    time.sleep(min(2**attempt, max_delay))
