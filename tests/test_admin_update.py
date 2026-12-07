"""Owner-only /admin screen: refusal, busy guard, confirm gate, success/failure."""

from __future__ import annotations

import asyncio

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from telethon import TelegramClient, events
from telethon.sessions import MemorySession

from media_bot_v2.credits.service import CreditsService
from media_bot_v2.db.models import Base
from media_bot_v2.queue.limiter import ConcurrencyLimiter
from media_bot_v2.telegram import admin, texts
from media_bot_v2.telegram.router import register_handlers
from media_bot_v2.updates import ytdlp_update

OWNER = 7
STRANGER = 99


class _Event:
    def __init__(self, sender_id: int, data: bytes | None = None):
        self.sender_id = sender_id
        self.data = data
        self.responses: list[tuple[str, dict]] = []
        self.edits: list[tuple[str, dict]] = []

    async def respond(self, text="", **kw):
        self.responses.append((text, kw))

    async def edit(self, text="", **kw):
        self.edits.append((text, kw))


class _Client(TelegramClient):
    def __init__(self):
        super().__init__(MemorySession(), 1, "hash")
        self.sent: list[tuple] = []

    async def send_message(self, entity, message="", **kw):
        self.sent.append((entity, message))


def _setup(monkeypatch, *, result=None, latest=("2.0", "3.0"), archive=None, on_exit=None):
    client = _Client()
    limiter = ConcurrencyLimiter(global_limit=2, per_user_limit=2)
    exits: list[int] = []
    calls: list[str] = []
    monkeypatch.setattr(ytdlp_update, "installed_versions", lambda: ("1.0", "1.0"))
    monkeypatch.setattr(ytdlp_update, "latest_versions", lambda: latest)

    def fake_update(uv_bin=None):
        calls.append("update")
        return result

    monkeypatch.setattr(ytdlp_update, "update", fake_update)
    admin.register_admin_handlers(
        client, owner_ids=[OWNER], limiter=limiter, archive_channel=archive,
        exit_func=on_exit or (lambda: exits.append(1)),
    )
    return client, limiter, exits, calls


def _handler(client, kind):
    for cb, ev in client.list_event_handlers():
        if isinstance(ev, kind):
            return cb
    raise AssertionError(kind)


def _ok():
    return ytdlp_update.UpdateResult(ok=True, old_ytdlp="1.0", old_ejs="1.0", new_ytdlp="2.0", new_ejs="3.0")


async def test_non_owner_gets_nothing(monkeypatch):
    client, _, _, calls = _setup(monkeypatch)
    msg = _Event(STRANGER)
    await _handler(client, events.NewMessage)(msg)
    assert msg.responses == []
    click = _Event(STRANGER, admin.CB_CONFIRM)
    await _handler(client, events.CallbackQuery)(click)
    assert click.edits == [] and calls == []


async def test_owner_sees_screen_with_bytes_buttons(monkeypatch):
    client, *_ = _setup(monkeypatch)
    msg = _Event(OWNER)
    await _handler(client, events.NewMessage)(msg)
    text, kw = msg.responses[0]
    assert "1.0" in text
    datas = [b.type.data for row in kw["buttons"] for b in row]
    assert datas == [b"adm:check", b"adm:update"]


async def test_check_edits_in_place_and_reports_pypi_failure(monkeypatch):
    client, *_ = _setup(monkeypatch, latest=None)
    click = _Event(OWNER, admin.CB_CHECK)
    await _handler(client, events.CallbackQuery)(click)
    assert click.edits[-1][0].endswith(texts.ADMIN_CHECK_FAILED)


async def test_busy_refuses_without_installing(monkeypatch):
    client, limiter, exits, calls = _setup(monkeypatch, result=_ok())
    release = asyncio.Event()

    async def hold():
        async with limiter.slot(1):
            await release.wait()

    task = asyncio.create_task(hold())
    await asyncio.sleep(0)
    assert limiter.active_count == 1
    click = _Event(OWNER, admin.CB_CONFIRM)
    await _handler(client, events.CallbackQuery)(click)
    release.set()
    await task
    assert limiter.active_count == 0
    assert click.edits[-1][0] == texts.ADMIN_BUSY.format(count=1)
    assert calls == [] and exits == []


async def test_update_button_only_asks_for_confirmation(monkeypatch):
    client, _, exits, calls = _setup(monkeypatch, result=_ok())
    click = _Event(OWNER, admin.CB_UPDATE)
    await _handler(client, events.CallbackQuery)(click)
    assert click.edits[-1][0] == texts.ADMIN_CONFIRM
    assert calls == [] and exits == []


async def test_success_replies_then_exits(monkeypatch):
    order: list[str] = []
    client, _, exits, calls = _setup(monkeypatch, result=_ok(), on_exit=lambda: order.append("exit"))
    click = _Event(OWNER, admin.CB_CONFIRM)
    orig_edit = click.edit

    async def edit(text="", **kw):
        await orig_edit(text, **kw)
        order.append("edit")

    click.edit = edit
    await _handler(client, events.CallbackQuery)(click)
    assert order[-1] == "exit" and order.count("exit") == 1 and "edit" in order
    assert "2.0" in click.edits[-1][0]
    assert calls == ["update"] and exits == []


async def test_failure_keeps_running_reports_reason_and_alerts(monkeypatch):
    bad = ytdlp_update.UpdateResult(ok=False, failure_reason="verify blew up", rolled_back=True)
    client, _, exits, _calls = _setup(monkeypatch, result=bad, archive=-100123)
    click = _Event(OWNER, admin.CB_CONFIRM)
    await _handler(client, events.CallbackQuery)(click)
    assert exits == []
    assert "verify blew up" in click.edits[-1][0]
    assert len(client.sent) == 1 and client.sent[0][0] == -100123


def test_admin_not_in_help_and_router_wires_it():
    assert "/admin" not in texts.HELP
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    client = TelegramClient(MemorySession(), 1, "hash")
    register_handlers(
        client, session_factory=sf,
        credits_service=CreditsService(sf, enable_vip=True, owner_ids=[], free_weekly_bytes=1),
        free_download=3, pipeline=object(), archive_channel=None,
        max_download_size=1024, owner_ids=[OWNER],
    )
    names = [cb.__name__ for cb, _ in client.list_event_handlers()]
    assert "admin_handler" in names and "admin_callback" in names
