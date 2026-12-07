"""Typed configuration loaded from environment variables / .env.

Variable names are LOCKED to match the old bot (src/config/config.py) where
the same setting is reused, so the existing systemd unit / .env on the
server keeps working unchanged during cutover. New variables introduced by
this rewrite are documented in spec/SPEC.md.
"""

from __future__ import annotations

from math import ceil

from pydantic import AliasChoices, Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The old bot's Telethon session file name. Starting this bot with the same
# session name would open/corrupt the old bot's live MTProto session while
# it's running in production against the same bot token.
OLD_BOT_SESSION_NAME = "main"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Telegram core (same token/app as the old bot; do not rotate) ---
    app_id: int = Field(validation_alias="APP_ID")
    app_hash: str = Field(validation_alias="APP_HASH")
    bot_token: str = Field(validation_alias="BOT_TOKEN")
    owner: str = Field(default="", validation_alias="OWNER")

    # Telethon session file name. MUST differ from the old bot's ("main"), or
    # starting this bot would corrupt/steal the old bot's live MTProto
    # session while it's running in production against the same bot token.
    session_name: str = Field(default="v2", validation_alias="SESSION_NAME")

    # Flood wait handling: seconds Telethon will automatically sleep internally
    # when Telegram returns FLOOD_WAIT / FLOOD_PREMIUM_WAIT. Kraken sets this to 0
    # so flood wait errors surface immediately to our custom retry/lane-reduction
    # logic rather than silently sleeping in Telethon for up to 60s. Default is 0
    # (Kraken parity), but configurable via FLOOD_SLEEP_THRESHOLD so it can be
    # reverted to Telethon's default (60) without code changes if ever desired.
    flood_sleep_threshold: int = Field(default=0, ge=0, validation_alias="FLOOD_SLEEP_THRESHOLD")

    # --- Database (same DSN/schema as the old bot) ---
    db_dsn: str = Field(default="sqlite:///database.sqlite3", validation_alias="DB_DSN")

    # --- Credits / VIP ---
    enable_vip: bool = Field(default=False, validation_alias="ENABLE_VIP")
    # Deprecated. Parsed for compatibility with existing environment files,
    # but ignored for the free credit grant and bandwidth cap.
    free_download: int = Field(default=3, validation_alias="FREE_DOWNLOAD")
    free_bandwidth: int = Field(default=2_147_483_648, validation_alias="FREE_BANDWIDTH")
    free_weekly_bytes: int = Field(default=10 * 1024**3, validation_alias="FREE_WEEKLY_BYTES")
    # One credit per this many MB delivered in a request (rounded up, min 1).
    # 200 matches the old bot.
    mb_per_credit: int = Field(default=200, gt=0, validation_alias="MB_PER_CREDIT")

    # --- Archive channel ---
    # `int | str | None`, not `str | None`: Telethon resolves a numeric-ish
    # string (any string of digits, optionally with a leading `-`, e.g. the
    # `-100...` supergroup/channel IDs Telegram uses) as a *phone number*
    # via `GetContactsRequest` - which bots are not allowed to call, so a
    # numeric channel ID passed as a plain string always fails with
    # "Cannot get entity by phone number as a bot". `_normalize_archive_channel`
    # below converts a digit string to `int` (which Telethon resolves as a
    # peer ID, correctly) and leaves an `@username` as `str`; anything else
    # is a configuration error raised at startup, not a silent failure
    # discovered later in an archive-copy warning log.
    archive_channel: int | str | None = Field(default=None, validation_alias="ARCHIVE_CHANNEL")

    # --- Error reporting to the archive channel ---
    error_reports_enabled: bool = Field(default=True, validation_alias="ERROR_REPORTS_ENABLED")
    # `int | str | None`, normalized the same way as archive_channel below -
    # falls back to archive_channel at bootstrap time when left unset.
    error_report_channel: int | str | None = Field(
        default=None, validation_alias="ERROR_REPORT_CHANNEL"
    )
    # Comma-separated `kind` values to silence (e.g. "not_media,too_large").
    error_report_skip: str = Field(default="", validation_alias="ERROR_REPORT_SKIP")
    error_report_dedup_seconds: float = Field(
        default=600.0, ge=0, validation_alias="ERROR_REPORT_DEDUP_SECONDS"
    )
    # 0 would silently disable all reporting, which is what ERROR_REPORTS_ENABLED=false
    # is for - a bad env value here must fail loudly at startup, not look like "it works".
    error_report_max_per_minute: int = Field(
        default=10, ge=1, validation_alias="ERROR_REPORT_MAX_PER_MINUTE"
    )
    # 0/negative breaks `collections.deque(maxlen=...)` (ValueError) inside the
    # request_log_scope() opened at the start of every download - a typo here
    # must fail at startup, not fail every single request with a misleading error.
    request_log_max_lines: int = Field(default=300, ge=1, validation_alias="REQUEST_LOG_MAX_LINES")

    @field_validator("archive_channel", "error_report_channel", mode="before")
    @classmethod
    def _normalize_archive_channel(cls, value: object, info: ValidationInfo) -> int | str | None:
        if value is None or isinstance(value, int):
            return value
        text = str(value).strip()
        if not text:
            return None
        if text.startswith("@"):
            return text
        digits = text.removeprefix("-")
        if digits.isdigit():
            return int(text)
        env_name = (
            "ARCHIVE_CHANNEL" if info.field_name == "archive_channel" else "ERROR_REPORT_CHANNEL"
        )
        raise ValueError(
            f"{env_name}={text!r} אינו בפורמט נתמך. "
            "השתמשו במזהה מספרי של ערוץ/סופרגרופ (למשל -1003534083142) "
            "או בשם משתמש של ערוץ ציבורי שמתחיל ב-@ (למשל @my_channel)."
        )

    # --- Local storage for in-flight downloads (deleted after each upload) ---
    download_dir: str = Field(default="downloads", validation_alias="DOWNLOAD_DIR")

    # --- Logging ---
    log_file: str = Field(default="logs/bot.log", validation_alias="LOG_FILE")
    log_max_bytes: int = Field(default=10 * 1024 * 1024, validation_alias="LOG_MAX_BYTES")
    log_backup_count: int = Field(default=5, validation_alias="LOG_BACKUP_COUNT")
    # Mirror logs to stdout so `journalctl -u download-bot-v2` shows them.
    log_to_console: bool = Field(default=True, validation_alias="LOG_TO_CONSOLE")

    # --- YouTube / Network options ---
    force_ipv4: bool = Field(default=False, validation_alias="FORCE_IPV4")
    potoken: str | None = Field(default=None, validation_alias="POTOKEN")
    # Base URL of a self-hosted PO token provider server (e.g. bgutil-ytdlp-pot-provider,
    # see docs/DEPLOY.md). Optional: only used by media_bot_v2.preflight to verify the
    # provider is reachable before cutover; the engine itself only consumes POTOKEN above.
    potoken_provider_url: str | None = Field(default=None, validation_alias="POTOKEN_PROVIDER_URL")
    # Path to the uv binary used by the manual yt-dlp updater (default: found on PATH).
    uv_bin: str | None = Field(default=None, validation_alias="UV_BIN")
    youtube_cookies_file: str | None = Field(default=None, validation_alias="YOUTUBE_COOKIES_FILE")
    youtube_player_client: str | None = Field(
        default=None,
        validation_alias=AliasChoices("YOUTUBE_PLAYER_CLIENT", "PLAYER_CLIENT"),
    )
    youtube_js_runtimes: str | None = Field(
        default=None,
        validation_alias=AliasChoices("YOUTUBE_JS_RUNTIMES", "JS_RUNTIMES"),
    )
    youtube_remote_components: str | None = Field(
        default=None,
        validation_alias=AliasChoices("YOUTUBE_REMOTE_COMPONENTS", "REMOTE_COMPONENTS"),
    )

    # --- Providers & Extraction Layer (M3/M6) ---
    tiktok_cookies_file: str | None = Field(default=None, validation_alias="TIKTOK_COOKIES_FILE")
    instagram_cookies_file: str | None = Field(
        default=None, validation_alias="INSTAGRAM_COOKIES_FILE"
    )
    facebook_cookies_file: str | None = Field(
        default=None, validation_alias="FACEBOOK_COOKIES_FILE"
    )
    reddit_client_id: str | None = Field(default=None, validation_alias="REDDIT_CLIENT_ID")
    reddit_client_secret: str | None = Field(default=None, validation_alias="REDDIT_CLIENT_SECRET")
    reddit_user_agent: str | None = Field(default=None, validation_alias="REDDIT_USER_AGENT")
    reddit_max_height: int = Field(default=720, gt=0, validation_alias="REDDIT_MAX_HEIGHT")
    tiktok_providers: str = Field(
        default="tikwm,tikdownloader,musicaldown,cobalt",
        validation_alias="TIKTOK_PROVIDERS",
    )
    youtube_providers: str = Field(
        default="ytmp3,cobalt",
        validation_alias="YOUTUBE_PROVIDERS",
    )
    disabled_providers: str = Field(
        default="",
        validation_alias="DISABLED_PROVIDERS",
    )
    cobalt_url: str | None = Field(default=None, validation_alias="COBALT_URL")
    # No default: this key belongs to the ytmp3.gl/gammacloud.net service,
    # not to this codebase - a committed fallback here is a leaked secret the
    # moment the repo is public. Unset means the provider is skipped
    # entirely (see build_provider_registry below), not attempted with an
    # empty key.
    ytmp3_api_key: str | None = Field(default=None, validation_alias="YTMP3_API_KEY")
    provider_timeout: float = Field(default=15.0, validation_alias="PROVIDER_TIMEOUT")
    provider_failure_threshold: int = Field(
        default=3, validation_alias="PROVIDER_FAILURE_THRESHOLD"
    )
    provider_cooldown_seconds: int = Field(
        default=300, validation_alias="PROVIDER_COOLDOWN_SECONDS"
    )

    # --- Concurrency limits ---
    # NOTE: workers/user_workers gate how many requests may be *in flight*
    # (asyncio.Semaphore only). The actual ceiling on blocking work inside a
    # request (download, mp3 conversion, ffprobe, split, upload part I/O) is
    # thread_pool_size below - see media_bot_v2/executor.py. Raising workers
    # without also raising thread_pool_size changes nothing.
    workers: int = Field(default=100, validation_alias="WORKERS")
    # 2 -> 5 (M11.11): 2 let a single active user queue behind their own
    # cap while WORKERS=100 sat mostly idle; 5 gives one user real headroom
    # without letting them monopolize the global pool.
    user_workers: int = Field(default=5, validation_alias="USER_WORKERS")
    # The dedicated thread pool's size - the real concurrency ceiling for
    # to_thread work (see media_bot_v2/executor.py's module docstring for
    # why Python's default executor, min(32, cpu+4), silently capped this
    # regardless of WORKERS/USER_WORKERS).
    thread_pool_size: int = Field(default=48, gt=0, validation_alias="THREAD_POOL_SIZE")
    # Account-health ceiling on concurrent *uploads* (not downloads), each of
    # which may open up to UPLOAD_CONNECTIONS real TCP connections to
    # Telegram - see media_bot_v2/telegram/parallel_upload.py's module
    # docstring for why this is bounded separately from WORKERS.
    upload_concurrency_limit: int = Field(
        default=20, gt=0, validation_alias="UPLOAD_CONCURRENCY_LIMIT"
    )

    # --- Request timeout budget ---
    request_timeout: float = Field(default=600.0, validation_alias="REQUEST_TIMEOUT")
    upload_timeout: float = Field(default=600.0, validation_alias="UPLOAD_TIMEOUT")
    # Parallel upload lanes per file (1..5). Above 5 is clamped to 5; below 1 is
    # an error. More lanes upload faster but raise the FLOOD_WAIT risk.
    upload_workers: int = Field(default=5, validation_alias="UPLOAD_WORKERS")
    # Real TCP connections used by one upload (1..5, at most UPLOAD_WORKERS).
    # 1 = every lane shares the main connection (M10 behaviour).
    upload_connections: int = Field(default=5, validation_alias="UPLOAD_CONNECTIONS")
    # Budget for making a video Telegram-playable (ffmpeg). Separate from, and
    # smaller than, the upload budget; on expiry the original file is sent.
    convert_timeout: float = Field(default=180.0, validation_alias="CONVERT_TIMEOUT")

    # --- Download limits ---
    # Telegram's native single-file cap; the splitter chops anything bigger
    # into parts of this size (media_bot_v2/upload/splitter.py's
    # TG_NORMAL_MAX_SIZE). Not user-configurable - kept as a constant for
    # clarity, and as the floor `max_download_size` below is validated against.
    tg_normal_max_size: int = 2000 * 1024 * 1024
    # DownloadGuard's cap on what the bot will download at all (M12.5: a
    # legitimate 4.7GB YouTube video was refused with no way for the operator
    # to raise this from the environment). Default kept at the old hard-coded
    # 4 GiB; `gt=0` and the validator below reject a value that would make
    # every download pointless (nothing could ever be big enough to need the
    # splitter) or break the server at startup rather than on the next request.
    max_download_size: int = Field(
        default=4 * 1024 * 1024 * 1024, gt=0, validation_alias="MAX_DOWNLOAD_SIZE"
    )

    # --- HLS (m3u8) ---
    # Automatic master-playlist variant cap: highest declared RESOLUTION
    # height <= this value, falling back to the lowest variant if none
    # qualify. Matches the router's existing YouTube default (spec/PLAN-M3U8.md).
    hls_max_height: int = Field(default=720, gt=0, validation_alias="HLS_MAX_HEIGHT")
    hls_segment_workers: int = Field(default=8, ge=1, le=32, validation_alias="HLS_SEGMENT_WORKERS")
    hls_max_gap_ratio: float = Field(default=0.02, ge=0, le=1, validation_alias="HLS_MAX_GAP_RATIO")
    hls_window_sample_requests: int = Field(
        default=6, ge=3, le=10, validation_alias="HLS_WINDOW_SAMPLE_REQUESTS"
    )
    hls_confirm_ttl_seconds: int = Field(
        default=600, ge=60, le=3600, validation_alias="HLS_CONFIRM_TTL_SECONDS"
    )
    hls_max_playlist_depth: int = Field(
        default=3, ge=1, validation_alias="HLS_MAX_PLAYLIST_DEPTH"
    )
    hls_max_playlist_bytes: int = Field(
        default=4 * 1024 * 1024, ge=1024, validation_alias="HLS_MAX_PLAYLIST_BYTES"
    )
    hls_max_segments: int = Field(default=10_000, ge=1, validation_alias="HLS_MAX_SEGMENTS")

    # --- Page scan (static HTML media picker, v1) ---
    page_scan_enabled: bool = Field(default=True, validation_alias="PAGE_SCAN_ENABLED")
    page_scan_timeout: float = Field(default=15.0, validation_alias="PAGE_SCAN_TIMEOUT")
    page_scan_max_bytes: int = Field(default=3_145_728, validation_alias="PAGE_SCAN_MAX_BYTES")
    page_scan_max_candidates: int = Field(default=20, validation_alias="PAGE_SCAN_MAX_CANDIDATES")
    page_scan_ttl_seconds: int = Field(default=600, validation_alias="PAGE_SCAN_TTL_SECONDS")
    page_scan_max_per_hour: int = Field(default=20, validation_alias="PAGE_SCAN_MAX_PER_HOUR")

    @field_validator("max_download_size")
    @classmethod
    def _max_download_size_at_least_split_threshold(cls, value: int, info: ValidationInfo) -> int:
        tg_normal_max_size = info.data.get("tg_normal_max_size", 2000 * 1024 * 1024)
        if value < tg_normal_max_size:
            raise ValueError(
                f"MAX_DOWNLOAD_SIZE={value} is smaller than the splitter's per-part cap "
                f"({tg_normal_max_size} bytes) - nothing downloaded would ever be large "
                "enough to need splitting for upload. Raise MAX_DOWNLOAD_SIZE to at least "
                "that value."
            )
        return value

    @field_validator("upload_workers")
    @classmethod
    def _clamp_upload_workers(cls, value: int) -> int:
        if value < 1:
            raise ValueError(f"UPLOAD_WORKERS must be between 1 and 5 (got {value})")
        return min(value, 5)

    @field_validator("upload_connections")
    @classmethod
    def _clamp_upload_connections(cls, value: int) -> int:
        if value < 1:
            raise ValueError(f"UPLOAD_CONNECTIONS must be between 1 and 5 (got {value})")
        return min(value, 5)

    @field_validator("session_name")
    @classmethod
    def _forbid_old_bot_session_name(cls, value: str) -> str:
        if value == OLD_BOT_SESSION_NAME:
            raise ValueError(
                f"SESSION_NAME={OLD_BOT_SESSION_NAME!r} is the old bot's live session file. "
                "Starting this bot with it would corrupt that session while the old bot is "
                "running in production. Set SESSION_NAME to something else (default 'v2')."
            )
        return value

    @property
    def weekly_credits(self) -> int:
        return ceil(self.free_weekly_bytes / (self.mb_per_credit * 1024 * 1024))

    @property
    def owner_ids(self) -> list[int]:
        return [int(i.strip()) for i in self.owner.split(",") if i.strip().isdigit()]

    @property
    def parsed_tiktok_providers(self) -> list[str]:
        return [p.strip().lower() for p in self.tiktok_providers.split(",") if p.strip()]

    @property
    def parsed_youtube_providers(self) -> list[str]:
        return [p.strip().lower() for p in self.youtube_providers.split(",") if p.strip()]

    @property
    def parsed_disabled_providers(self) -> set[str]:
        return {p.strip().lower() for p in self.disabled_providers.split(",") if p.strip()}

    @property
    def parsed_error_report_skip(self) -> set[str]:
        return {p.strip().lower() for p in self.error_report_skip.split(",") if p.strip()}


def load_settings() -> Settings:
    return Settings()
