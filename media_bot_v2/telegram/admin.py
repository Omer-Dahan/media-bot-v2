"""Owner-only /admin screen: shows yt-dlp versions, checks PyPI, runs the updater.

Non-owners get no reply at all (the same silence as any unknown command), and
the screen is deliberately absent from the public /help text. A successful
update replies first and then exits the process with a non-zero code so
systemd restarts it; no second process is spawned and nothing is exec'd.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import Any

from telethon import Button, TelegramClient, events
from telethon.errors import MessageNotModifiedError

from media_bot_v2.executor import run_in_thread
from media_bot_v2.queue.limiter import ConcurrencyLimiter
from media_bot_v2.telegram import texts
from media_bot_v2.telegram.callback_data import encode
from media_bot_v2.telegram.flood_wait import call_with_flood_retry
from media_bot_v2.updates import ytdlp_update

logger = logging.getLogger(__name__)

CB_CHECK = encode("adm", "check")
CB_UPDATE = encode("adm", "update")
CB_CONFIRM = encode("adm", "confirm")
CB_CANCEL = encode("adm", "cancel")

RESTART_EXIT_CODE = 75


def _default_exit() -> None:
    logging.shutdown()
    os._exit(RESTART_EXIT_CODE)


def _main_buttons() -> list[list[Button]]:
    return [[Button.inline(texts.ADMIN_BTN_CHECK, CB_CHECK)],
            [Button.inline(texts.ADMIN_BTN_UPDATE, CB_UPDATE)]]


def _confirm_buttons() -> list[list[Button]]:
    return [[Button.inline(texts.ADMIN_BTN_CONFIRM, CB_CONFIRM),
             Button.inline(texts.ADMIN_BTN_CANCEL, CB_CANCEL)]]


def _screen_text(latest: tuple[str, str] | None | bool = False) -> str:
    """`latest`: False = not checked, None = lookup failed, tuple = PyPI versions."""
    ytdlp, ejs = ytdlp_update.installed_versions()
    text = texts.ADMIN_SCREEN.format(ytdlp=ytdlp or "?", ejs=ejs or "?")
    if latest is False:
        return text
    if latest is None:
        return text + texts.ADMIN_CHECK_FAILED
    text += texts.ADMIN_LATEST.format(ytdlp=latest[0], ejs=latest[1])
    current = (ytdlp, ejs)
    return text + (texts.ADMIN_UP_TO_DATE if current == latest else texts.ADMIN_UPDATE_AVAILABLE)


def register_admin_handlers(
    client: TelegramClient,
    *,
    owner_ids: list[int],
    limiter: ConcurrencyLimiter,
    archive_channel: int | str | None,
    uv_bin: str | None = None,
    exit_func: Callable[[], None] = _default_exit,
) -> None:
    owners = set(owner_ids)

    async def _edit(event: Any, text: str, buttons: Any) -> None:
        try:
            await call_with_flood_retry(event.edit, text, buttons=buttons)
        except MessageNotModifiedError:
            pass

    @client.on(events.NewMessage(pattern=r"^/admin(@\w+)?\s*$"))
    async def admin_handler(event: events.NewMessage.Event) -> None:
        if event.sender_id not in owners:
            return
        await call_with_flood_retry(event.respond, _screen_text(), buttons=_main_buttons())

    @client.on(events.CallbackQuery(pattern=rb"^adm:"))
    async def admin_callback(event: events.CallbackQuery.Event) -> None:
        if event.sender_id not in owners:
            return
        action = event.data
        if action == CB_CHECK:
            await _edit(event, texts.ADMIN_CHECKING, None)
            latest = await run_in_thread(ytdlp_update.latest_versions)
            await _edit(event, _screen_text(latest), _main_buttons())
        elif action == CB_UPDATE:
            await _edit(event, texts.ADMIN_CONFIRM, _confirm_buttons())
        elif action == CB_CANCEL:
            await _edit(event, _screen_text(), _main_buttons())
        elif action == CB_CONFIRM:
            await _run_update(event)

    async def _run_update(event: Any) -> None:
        busy = limiter.active_count
        if busy > 0:
            await _edit(event, texts.ADMIN_BUSY.format(count=busy), _main_buttons())
            return
        await _edit(event, texts.ADMIN_UPDATING, None)
        try:
            result = await run_in_thread(ytdlp_update.update, uv_bin)
        except Exception as exc:
            logger.exception("yt-dlp update crashed")
            result = ytdlp_update.UpdateResult(ok=False, failure_reason=f"{type(exc).__name__}: {exc}")
        if result.ok:
            await _edit(
                event,
                texts.ADMIN_UPDATE_OK.format(
                    old_y=result.old_ytdlp or "?", new_y=result.new_ytdlp or "?",
                    old_e=result.old_ejs or "?", new_e=result.new_ejs or "?",
                ),
                None,
            )
            exit_func()
            return
        reason = result.failure_reason or "unknown"
        text = texts.ADMIN_UPDATE_FAILED.format(reason=reason)
        if result.rolled_back:
            text += texts.ADMIN_UPDATE_FAILED_ROLLED_BACK
        await _edit(event, text, _main_buttons())
        if archive_channel is not None:
            try:
                await client.send_message(archive_channel, texts.ADMIN_ALERT.format(reason=reason))
            except Exception:
                logger.warning("Failed to send update-failure alert", exc_info=True)
