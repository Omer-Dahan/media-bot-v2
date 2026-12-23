# Operator guide

Facts here come from the code and files in this repo. Settings are read through `Settings` in `media_bot_v2/config.py`, which loads `.env` from the working directory (`config.py:22-23`). Cutover steps live in `docs/DEPLOY.md`; this file is the quick reference.

## 1. Environment variables

"Required" means the field has no default, so startup fails without it. Lines are in `media_bot_v2/config.py` unless another path is given.

### Telegram, database, credits

| Name | Purpose | Required | Default | Read at |
|------|---------|----------|---------|---------|
| `APP_ID` | Telegram API id | yes | none | config.py:26 |
| `APP_HASH` | Telegram API hash | yes | none | config.py:27 |
| `BOT_TOKEN` | Bot token | yes | none | config.py:28 |
| `OWNER` | Owner id/handle | no | empty | config.py:29 |
| `SESSION_NAME` | Telethon session file name; must not equal the old bot's `main` | no | `v2` | config.py:34 |
| `FLOOD_SLEEP_THRESHOLD` | Seconds Telethon sleeps itself on FloodWait | no | `0` | config.py:42 |
| `DB_DSN` | SQLAlchemy DSN; MySQL in prod, e.g. `mysql+pymysql://user:password@host/dbname` | no | `sqlite:///database.sqlite3` | config.py:45 |
| `ENABLE_VIP` | VIP switch | no | `false` | config.py:48 |
| `FREE_DOWNLOAD` | Deprecated, parsed and ignored | no | `3` | config.py:51 |
| `FREE_BANDWIDTH` | Deprecated, parsed and ignored | no | `2147483648` | config.py:52 |
| `FREE_WEEKLY_BYTES` | Weekly free byte quota | no | `10 GiB` | config.py:53 |
| `MB_PER_CREDIT` | MB delivered per credit (must be > 0) | no | `200` | config.py:56 |

### Archive channel and error reports

| Name | Purpose | Required | Default | Read at |
|------|---------|----------|---------|---------|
| `ARCHIVE_CHANNEL` | Archive/cache channel: `-100...` id or `@username`; anything else fails at startup | no | unset (archive copy and v2 cache skipped, warned at boot) | config.py:69, bootstrap.py:81 |
| `ERROR_REPORTS_ENABLED` | Send error reports | no | `true` | config.py:72 |
| `ERROR_REPORT_CHANNEL` | Report target, falls back to `ARCHIVE_CHANNEL` | no | unset | config.py:76 |
| `ERROR_REPORT_SKIP` | Comma-separated report kinds to silence | no | empty | config.py:79 |
| `ERROR_REPORT_DEDUP_SECONDS` | Dedup window | no | `600` | config.py:81 |
| `ERROR_REPORT_MAX_PER_MINUTE` | Rate cap (>= 1) | no | `10` | config.py:86 |
| `REQUEST_LOG_MAX_LINES` | Per-request log buffer (>= 1) | no | `300` | config.py:91 |

### Storage and logging

| Name | Purpose | Required | Default | Read at |
|------|---------|----------|---------|---------|
| `DOWNLOAD_DIR` | In-flight downloads, deleted after upload | no | `downloads` | config.py:116 |
| `LOG_FILE` | JSON-lines log file | no | `logs/bot.log` | config.py:119 |
| `LOG_MAX_BYTES` | Rotation size | no | `10485760` | config.py:120 |
| `LOG_BACKUP_COUNT` | Rotated files kept | no | `5` | config.py:121 |
| `LOG_TO_CONSOLE` | Mirror logs to stdout (journal) | no | `true` | config.py:123 |

### YouTube and network

| Name | Purpose | Required | Default | Read at |
|------|---------|----------|---------|---------|
| `FORCE_IPV4` | Force IPv4 | no | `false` | config.py:126 |
| `POTOKEN` | Static YouTube PO token | no | unset | config.py:127 |
| `POTOKEN_PROVIDER_URL` | bgutil provider URL, used only by preflight | no | unset | config.py:131 |
| `UV_BIN` | `uv` binary for the /admin yt-dlp updater | no | `uv` on PATH | config.py:133, updates/ytdlp_update.py:92 |
| `YOUTUBE_COOKIES_FILE` | Netscape cookies file | no | unset | config.py:134 |
| `YOUTUBE_PLAYER_CLIENT`, alias `PLAYER_CLIENT` | yt-dlp player client override | no | engine default | config.py:137, engines/youtube.py:260 |
| `YOUTUBE_JS_RUNTIMES`, alias `JS_RUNTIMES` | JS runtimes for yt-dlp | no | `deno`, `node` (`DEFAULT_JS_RUNTIMES`) | config.py:141, engines/youtube.py:644 |
| `YOUTUBE_REMOTE_COMPONENTS`, alias `REMOTE_COMPONENTS` | yt-dlp remote components | no | unset | config.py:145, engines/youtube.py:646 |

### Other engines and providers

| Name | Purpose | Required | Default | Read at |
|------|---------|----------|---------|---------|
| `TIKTOK_COOKIES_FILE` | TikTok cookies | no | unset | config.py:149 |
| `INSTAGRAM_COOKIES_FILE` | Instagram cookies | no | unset | config.py:151, engines/instagram.py:271 |
| `FACEBOOK_COOKIES_FILE` | Facebook cookies | no | unset | config.py:154, engines/facebook.py:438 |
| `INSTAGRAM_IMPERSONATE` | curl_cffi impersonation target | no | `chrome` | engines/instagram.py:329 |
| `FACEBOOK_IMPERSONATE` | curl_cffi impersonation target | no | `chrome` | engines/facebook.py:497 |
| `REDDIT_CLIENT_ID` | Reddit API id | no | unset | config.py:156, engines/reddit.py:403 |
| `REDDIT_CLIENT_SECRET` | Reddit API secret | no | unset | config.py:157, engines/reddit.py:404 |
| `REDDIT_USER_AGENT` | Reddit user agent | no | engine default | config.py:158, engines/reddit.py:405 |
| `REDDIT_MAX_HEIGHT` | Reddit max video height | no | `720` | config.py:159 |
| `TIKTOK_PROVIDERS` | Provider order | no | `tikwm,tikdownloader,musicaldown,cobalt` | config.py:162 |
| `YOUTUBE_PROVIDERS` | Provider order | no | `ytmp3,cobalt` | config.py:166 |
| `DISABLED_PROVIDERS` | Providers to skip | no | empty | config.py:170 |
| `COBALT_URL` | Cobalt instance URL | no | unset | config.py:172 |
| `YTMP3_API_KEY` | ytmp3 key; unset skips that provider | no | unset | config.py:178 |
| `PROVIDER_TIMEOUT` | Provider HTTP timeout, seconds | no | `15` | config.py:179 |
| `PROVIDER_FAILURE_THRESHOLD` | Consecutive failures before suppression | no | `3` | config.py:181 |
| `PROVIDER_COOLDOWN_SECONDS` | Suppression length | no | `300` | config.py:184 |

### Concurrency, timeouts, limits

| Name | Purpose | Required | Default | Read at |
|------|---------|----------|---------|---------|
| `WORKERS` | Global in-flight request cap | no | `100` | config.py:193 |
| `USER_WORKERS` | Per-user in-flight cap | no | `5` | config.py:197 |
| `THREAD_POOL_SIZE` | Real ceiling for blocking work (> 0) | no | `48` | config.py:202 |
| `UPLOAD_CONCURRENCY_LIMIT` | Concurrent uploads (> 0) | no | `20` | config.py:208 |
| `REQUEST_TIMEOUT` | Request budget, seconds | no | `600` | config.py:212 |
| `UPLOAD_TIMEOUT` | Upload budget, seconds | no | `600` | config.py:213 |
| `UPLOAD_WORKERS` | Upload lanes per file (1 to 5) | no | `5` | config.py:216 |
| `UPLOAD_CONNECTIONS` | TCP connections per upload (1 to 5) | no | `5` | config.py:219 |
| `CONVERT_TIMEOUT` | ffmpeg conversion budget; on expiry the original is sent | no | `180` | config.py:222 |
| `MAX_DOWNLOAD_SIZE` | Refuse downloads above this many bytes (> 0) | no | `4 GiB` | config.py:237 |
| `HLS_MAX_HEIGHT` | HLS variant height cap | no | `720` | config.py:244 |
| `HLS_SEGMENT_WORKERS` | Segment fetchers (1 to 32) | no | `8` | config.py:245 |
| `HLS_MAX_GAP_RATIO` | Tolerated missing-segment ratio (0 to 1) | no | `0.02` | config.py:246 |
| `HLS_WINDOW_SAMPLE_REQUESTS` | Live-window samples (3 to 10) | no | `6` | config.py:248 |
| `HLS_CONFIRM_TTL_SECONDS` | Confirm TTL (60 to 3600) | no | `600` | config.py:251 |
| `HLS_MAX_PLAYLIST_DEPTH` | Playlist nesting limit | no | `3` | config.py:254 |
| `HLS_MAX_PLAYLIST_BYTES` | Playlist size limit | no | `4 MiB` | config.py:257 |
| `HLS_MAX_SEGMENTS` | Segment count limit | no | `10000` | config.py:259 |
| `PAGE_SCAN_ENABLED` | HTML media picker | no | `true` | config.py:262 |
| `PAGE_SCAN_TIMEOUT` | Fetch timeout, seconds | no | `15` | config.py:263 |
| `PAGE_SCAN_MAX_BYTES` | Max page bytes | no | `3145728` | config.py:264 |
| `PAGE_SCAN_MAX_CANDIDATES` | Max candidates shown | no | `20` | config.py:265 |
| `PAGE_SCAN_TTL_SECONDS` | Result TTL | no | `600` | config.py:266 |
| `PAGE_SCAN_MAX_PER_HOUR` | Per-user hourly cap | no | `20` | config.py:267 |

`.env.example` lists the same names with comments.

## 2. Deploy and start

Proof files: `deploy/download-bot-v2.service`, `docs/DEPLOY.md`, `pyproject.toml`.

Install (`docs/DEPLOY.md` section 3):

```bash
git clone <this repo> /opt/media-bot-v2
cd /opt/media-bot-v2
uv sync
cp .env.example .env     # fill in APP_ID, APP_HASH, BOT_TOKEN, DB_DSN
uv run python -m media_bot_v2.preflight
```

`uv sync` is the only dependency sync command; versions are pinned in `uv.lock`. Preflight is read-only, prints PASS, FAIL, SKIP or WARN per check (database, session_name, js_runtime, yt_dlp_ejs, potoken_provider, youtube_readiness, ffmpeg, ffprobe, writable_directories, provider_health_table) and exits non-zero only on FAIL.

Service: copy `deploy/download-bot-v2.service` to `/etc/systemd/system/` and edit the CHANGE-ME lines.

- `WorkingDirectory=/opt/media-bot-v2` must contain `.env`.
- `ExecStart=/opt/media-bot-v2/.venv/bin/python -m media_bot_v2.bootstrap`.
- `Restart=always`, `RestartSec=10`, `TimeoutStopSec=120`, `KillMode=mixed`.
- `PATH` in the unit must include the directory of the JS runtime (deno, node or bun).

```bash
sudo systemctl daemon-reload
sudo systemctl enable download-bot-v2.service
sudo systemctl start download-bot-v2.service
journalctl -u download-bot-v2 -f
```

`docs/DEPLOY.md` writes the unit as `download-bot`; use whatever file name you installed. Do not start it while the old bot is still attached to the same `BOT_TOKEN` (comment in the unit file).

Ports and dependencies:

- The bot opens no listening port; it is a Telethon client making outbound connections.
- PO token provider on port 4416, optional: `docker run --name bgutil-provider -d -p 4416:4416 --init --restart unless-stopped brainicism/bgutil-ytdlp-pot-provider`, then `POTOKEN_PROVIDER_URL=http://127.0.0.1:4416` (`docs/DEPLOY.md:67,83`). The Python plugin `bgutil-ytdlp-pot-provider` is pinned in `pyproject.toml:15`.
- MySQL reachable via `DB_DSN`; pool settings in `media_bot_v2/db/session.py:17-22`. Tables include `video_cache` and `provider_health`.
- `ffmpeg` and `ffprobe` on PATH, plus deno, node or bun for yt-dlp (`docs/DEPLOY.md` section 2).
- Local disk: `DOWNLOAD_DIR` and the `LOG_FILE` directory must be writable.
- Cache: the v2 cache is a Telegram archive channel (`ARCHIVE_CHANNEL`) plus the `video_cache` table (`media_bot_v2/cache/video_cache.py`); there is no Redis.

## 3. Failure modes

Logs are JSON lines in `logs/bot.log` and in the journal (`journalctl -u download-bot-v2 -p warning --since "1 hour ago"`).

### Dead worker or process

- Recognise: `systemctl status download-bot-v2.service` shows restarts every 10 seconds; the journal ends with a traceback or with `Telegram flood wait on startup (...) exceeded limits; aborting` (`bootstrap.py:56`).
- A restart with exit status 75 is expected after the owner's /admin yt-dlp update (`telegram/admin.py:33`).
- Clear: fix the cause the traceback names. Bad `BOT_TOKEN`, unreachable `DB_DSN` or a malformed `ARCHIVE_CHANNEL` fail at startup. For a startup flood wait, wait it out; systemd retries every 10 seconds. Run `uv run python -m media_bot_v2.preflight` to isolate the failing check.
- Alive but unresponsive: requests queue behind `WORKERS` and `USER_WORKERS` (`queue/limiter.py`), and blocking work is capped by `THREAD_POOL_SIZE`. Raising `WORKERS` alone changes nothing (`config.py:187-192`).

### Expired cookies or tokens

- Recognise: user-facing failures that `telegram/retry.py:51-57` treats as operator-only: a message about missing JS runtime, `PO token` required, or an invalid cookies file. Instagram and X private/login errors are also classified as hopeless (`retry.py:36-45`). `Error report to archive failed` (`error_report.py:374`) means reports are not reaching the channel.
- Clear: export fresh Netscape cookies to the file named by `YOUTUBE_COOKIES_FILE`, `TIKTOK_COOKIES_FILE`, `INSTAGRAM_COOKIES_FILE` or `FACEBOOK_COOKIES_FILE`, then restart. For PO tokens, check the bgutil container (`docker ps`, `docker logs bgutil-provider`) and run preflight (`potoken_provider`, `youtube_readiness`); a static `POTOKEN` must be replaced by hand. If yt-dlp itself is stale, use the owner's /admin update.

### Rate limit or quota wall

- Telegram FloodWait: `Telegram flood wait (...) on <func> (attempt n/m); sleeping Ns before retry`, then `exceeded limits; raising` when the wait is too long (`telegram/flood_wait.py:101,112`). Clear: wait it out; lower `UPLOAD_WORKERS`, `UPLOAD_CONNECTIONS` or `UPLOAD_CONCURRENCY_LIMIT`. `FLOOD_SLEEP_THRESHOLD=0` makes Telethon surface waits at once.
- External provider wall: `Provider <name> on <platform> reached N consecutive failures; suppressed until <time>` (`providers/health.py:125`). Clear: nothing is required; it retries after `PROVIDER_COOLDOWN_SECONDS`. To stop using a provider, add it to `DISABLED_PROVIDERS`; to change the order, edit `TIKTOK_PROVIDERS` or `YOUTUBE_PROVIDERS`. State is in the `provider_health` table (`db/models.py:144`).
- User credit or weekly quota: `Could not load weekly quota for exhaustion message` (`telegram/router.py:406`) points at DB trouble; otherwise it is policy. Tune `FREE_WEEKLY_BYTES`, `MB_PER_CREDIT`.
- Reddit: set `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET` if anonymous access is throttled.

### Media host stopped answering

- Recognise: `Download failed for user=... url=...` (`router.py:910`), `Download pipeline failed` (`pipeline.py:741`), per-provider suppression lines as above, direct-link 401/403/404/410/451 classified hopeless (`retry.py:63-66`). Live HLS: `HLS live-window transient download failure` (`router.py:277`).
- Clear: confirm from the host with `curl -I <url>`. If one provider is dead, put it in `DISABLED_PROVIDERS`. Set `COBALT_URL` to a working instance. Raise `PROVIDER_TIMEOUT`, `REQUEST_TIMEOUT` or `PAGE_SCAN_TIMEOUT` only if the host is slow rather than down. Try `FORCE_IPV4=true` for hosts with broken IPv6.

### Disk full

- Recognise: writes failing with `No space left on device` inside `Download pipeline failed` tracebacks; `Failed to delete leftover path ...` (`pipeline.py:1063`) shows cleanup not keeping up. Files over 2 GB are split (`upload/splitter.py`), so parts and source can coexist. `MAX_DOWNLOAD_SIZE` defaults to 4 GiB per download.
- Clear: `df -h` on the `DOWNLOAD_DIR` and log volumes; remove stale files from `DOWNLOAD_DIR` while the service is stopped or idle; lower `MAX_DOWNLOAD_SIZE` or `WORKERS` to bound concurrent usage; rotated logs are bounded by `LOG_MAX_BYTES` times `LOG_BACKUP_COUNT`. Preflight `writable_directories` confirms both directories accept writes.
