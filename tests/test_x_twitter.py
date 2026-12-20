import asyncio
from pathlib import Path
from unittest import mock
from unittest.mock import AsyncMock

import pytest
import requests

from media_bot_v2.cache.video_cache import compute_cache_key
from media_bot_v2.engines.redgifs import RedGifsEngine
from media_bot_v2.engines.tiktok import TikTokEngine
from media_bot_v2.engines.x_twitter import (
    XDownloadError,
    XEngine,
    matches_x_url,
    parse_x_url,
    x_cache_id,
)
from media_bot_v2.telegram import texts
from media_bot_v2.telegram.retry import is_hopeless_failure
from media_bot_v2.telegram.router import _infer_platform
from tests.test_router import _FakeEvent, _find_url_handler, _make_router

MP4_HI = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x01" * 6000
MP4_LO = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x02" * 1000
MP4_B = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x03" * 2000

HI = "https://video.twimg.com/amplify_video/1/vid/avc1/1080x1920/hi.mp4?tag=29"
LO = "https://video.twimg.com/amplify_video/1/vid/avc1/320x568/lo.mp4?tag=29"
B = "https://video.twimg.com/ext_tw_video/2/pu/vid/avc1/720x1280/b.mp4"
BODIES = {HI: MP4_HI, LO: MP4_LO, B: MP4_B}


class FakeResp:
    def __init__(self, status=200, json_data=None, body=b"", headers=None, url="", text=""):
        self.status_code = status
        self._json = json_data
        self._body = body
        self.headers = headers or {}
        self.url = url
        self.text = text
        self.is_redirect = False
        self.is_permanent_redirect = False

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def iter_content(self, chunk_size=1):
        yield self._body

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def _video(url_list, kind="video"):
    return {
        "type": kind,
        "url": url_list[0],
        "formats": [{"url": "https://video.twimg.com/x/pl/a.m3u8", "container": "m3u8"}]
        + [{"url": u, "bitrate": 1000 * (len(url_list) - i), "container": "mp4"} for i, u in enumerate(url_list)],
    }


PHOTO = {"type": "photo", "url": "https://pbs.twimg.com/media/p.jpg"}


def _fx_tweet(media):
    return {
        "code": 200,
        "tweet": {
            "id": "123",
            "text": "hello world\nsecond line",
            "author": {"screen_name": "someone"},
            "media": {"all": media},
        },
    }


def _json(status, data):
    return FakeResp(status, json_data=data, headers={"Content-Type": "application/json"})


def _transport(calls, fx=None, vx=None, media_status=200):
    def fake(method, url, **kw):
        calls.append(url)
        if url.startswith("https://api.fxtwitter.com"):
            return fx() if callable(fx) else fx
        if url.startswith("https://api.vxtwitter.com"):
            return vx() if callable(vx) else vx
        body = BODIES[url]
        return FakeResp(
            media_status,
            body=body,
            headers={"Content-Type": "video/mp4", "Content-Length": str(len(body))},
            url=url,
        )

    return fake


def _run(url, tmp_path, transport, max_size=10_000_000):
    with (
        mock.patch("media_bot_v2.engines.ssrf_guard.assert_safe_url"),
        mock.patch("requests.request", side_effect=transport),
    ):
        return asyncio.run(XEngine(max_download_size=max_size).download(url, dest_dir=tmp_path))


@pytest.mark.parametrize(
    ("url", "tweet_id", "user", "index"),
    [
        ("https://x.com/i/status/2095213879504601260", "2095213879504601260", None, None),
        ("https://x.com/someone/status/123", "123", "someone", None),
        ("https://www.x.com/someone/status/123?s=20&t=abc", "123", "someone", None),
        ("https://mobile.x.com/i/status/123/", "123", None, None),
        ("https://twitter.com/some_one/status/123", "123", "some_one", None),
        ("https://www.twitter.com/i/status/123?s=46", "123", None, None),
        ("https://mobile.twitter.com/someone/status/123", "123", "someone", None),
        ("http://twitter.com/i/web/status/123", "123", None, None),
        ("https://x.com/someone/status/123/video/2", "123", "someone", 2),
        ("https://x.com/someone/status/123/photo/1?s=20", "123", "someone", 1),
    ],
)
def test_matches_every_form(url, tweet_id, user, index):
    assert matches_x_url(url)
    link = parse_x_url(url)
    assert (link.tweet_id, link.screen_name, link.media_index) == (tweet_id, user, index)


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/",
        "https://x.com/someone",
        "https://x.com/someone/likes",
        "https://x.com/i/status/abc",
        "https://evilx.com/i/status/123",
        "https://x.com.evil.com/i/status/123",
        "https://api.x.com/i/status/123",
        "https://notwitter.com/someone/status/123",
        "ftp://x.com/i/status/123",
    ],
)
def test_no_match(url):
    assert not matches_x_url(url)


def test_cache_id_ignores_host_handle_and_query():
    assert x_cache_id("https://x.com/i/status/123") == "123"
    assert x_cache_id("https://twitter.com/someone/status/123?s=20") == "123"
    assert x_cache_id("https://x.com/someone/status/123/video/2") == "123/2"


def test_happy_path_downloads_best_mp4_with_safe_name(tmp_path):
    calls: list[str] = []
    transport = _transport(calls, fx=_json(200, _fx_tweet([_video([HI, LO])])))
    result = _run("https://x.com/i/status/123?s=20", tmp_path, transport)
    assert len(result.file_paths) == 1
    path = Path(result.file_paths[0])
    assert path.name == "someone [123].mp4"
    assert path.read_bytes() == MP4_HI
    assert result.title == "hello world"
    assert calls[0] == "https://api.fxtwitter.com/status/123"
    assert HI in calls and LO not in calls and not any("m3u8" in c for c in calls)


def test_oversized_best_falls_back_to_smaller_rendition(tmp_path):
    calls: list[str] = []
    transport = _transport(calls, fx=_json(200, _fx_tweet([_video([HI, LO])])))
    result = _run("https://x.com/someone/status/123", tmp_path, transport, max_size=3000)
    assert Path(result.file_paths[0]).read_bytes() == MP4_LO
    assert calls[0] == "https://api.fxtwitter.com/someone/status/123"


def test_falls_back_to_vxtwitter_when_fxtwitter_down(tmp_path):
    calls: list[str] = []
    vx = {
        "tweetID": "123",
        "user_screen_name": "someone",
        "text": "",
        "media_extended": [{"type": "video", "url": HI}],
    }
    transport = _transport(
        calls,
        fx=FakeResp(503, headers={"Content-Type": "text/html"}, text="down"),
        vx=_json(200, vx),
    )
    result = _run("https://x.com/i/status/123", tmp_path, transport)
    assert Path(result.file_paths[0]).read_bytes() == MP4_HI
    assert result.title == "@someone 123"
    assert calls[1] == "https://api.vxtwitter.com/i/status/123"


def test_fxtwitter_false_404_still_tries_vxtwitter(tmp_path):
    calls: list[str] = []
    vx = {"tweetID": "123", "user_screen_name": "someone", "media_extended": [{"type": "video", "url": HI}]}
    transport = _transport(calls, fx=_json(404, {"code": 404, "tweet": None}), vx=_json(200, vx))
    result = _run("https://x.com/i/status/123", tmp_path, transport)
    assert Path(result.file_paths[0]).read_bytes() == MP4_HI


def test_multi_media_tweet_downloads_every_video_in_order_skipping_photos(tmp_path):
    calls: list[str] = []
    media = [PHOTO, _video([HI, LO]), _video([B], kind="gif")]
    result = _run("https://x.com/someone/status/123", tmp_path, _transport(calls, fx=_json(200, _fx_tweet(media))))
    names = [Path(p).name for p in result.file_paths]
    assert names == ["someone [123-2].mp4", "someone [123-3].mp4"]
    assert [Path(p).read_bytes() for p in result.file_paths] == [MP4_HI, MP4_B]
    assert not any("pbs.twimg.com" in c for c in calls)


def test_multi_media_link_naming_one_item_downloads_only_that_item(tmp_path):
    calls: list[str] = []
    media = [_video([HI]), _video([B])]
    result = _run(
        "https://x.com/someone/status/123/video/2", tmp_path, _transport(calls, fx=_json(200, _fx_tweet(media)))
    )
    assert [Path(p).read_bytes() for p in result.file_paths] == [MP4_B]
    assert HI not in calls


def test_link_naming_a_photo_is_no_video_not_another_item(tmp_path):
    calls: list[str] = []
    media = [PHOTO, _video([HI])]
    with pytest.raises(XDownloadError) as info:
        _run("https://x.com/someone/status/123/photo/1", tmp_path, _transport(calls, fx=_json(200, _fx_tweet(media))))
    assert str(info.value) == texts.X_NO_VIDEO
    assert HI not in calls


@pytest.mark.parametrize("media", [[], [PHOTO, PHOTO]])
def test_tweet_without_video_is_hebrew_error(tmp_path, media):
    with pytest.raises(XDownloadError) as info:
        _run("https://x.com/i/status/123", tmp_path, _transport([], fx=_json(200, _fx_tweet(media))))
    assert str(info.value) == texts.X_NO_VIDEO
    assert is_hopeless_failure(info.value)


def test_deleted_tweet_is_hebrew_error(tmp_path):
    vx_html = FakeResp(
        200,
        headers={"Content-Type": "text/html"},
        text="<meta content='Failed to scan your link! This may be due to ...' />",
    )
    transport = _transport([], fx=_json(404, {"code": 404, "message": "NOT_FOUND", "tweet": None}), vx=vx_html)
    with pytest.raises(XDownloadError) as info:
        _run("https://x.com/i/status/123", tmp_path, transport)
    assert str(info.value) == texts.X_NOT_FOUND
    assert is_hopeless_failure(info.value)


def test_protected_account_is_hebrew_error(tmp_path):
    vx_html = FakeResp(200, headers={"Content-Type": "text/html"}, text="Failed to scan your link!")
    transport = _transport([], fx=_json(401, {"code": 401, "message": "PRIVATE_TWEET"}), vx=vx_html)
    with pytest.raises(XDownloadError) as info:
        _run("https://x.com/someone/status/123", tmp_path, transport)
    assert str(info.value) == texts.X_PRIVATE


def test_all_resolvers_down_is_hebrew_error(tmp_path):
    def boom():
        raise requests.ConnectionError("refused")

    with pytest.raises(XDownloadError) as info:
        _run("https://x.com/i/status/123", tmp_path, _transport([], fx=boom, vx=boom))
    assert str(info.value) == texts.X_RESOLVER_DOWN
    assert not is_hopeless_failure(info.value)


def test_resolution_failure_is_not_cached(tmp_path):
    calls: list[str] = []
    state = {"fx": FakeResp(503, headers={"Content-Type": "text/html"})}
    transport = _transport(calls, fx=lambda: state["fx"], vx=FakeResp(503, headers={"Content-Type": "text/html"}))
    with pytest.raises(XDownloadError):
        _run("https://x.com/i/status/123", tmp_path / "a", transport)
    state["fx"] = _json(200, _fx_tweet([_video([HI])]))
    result = _run("https://x.com/i/status/123", tmp_path / "b", transport)
    assert Path(result.file_paths[0]).read_bytes() == MP4_HI


def test_infer_platform_x_and_other_hosts_unchanged():
    assert _infer_platform("https://x.com/i/status/123") == "x"
    assert _infer_platform("https://mobile.twitter.com/a/status/123") == "x"
    assert _infer_platform("https://x.com/someone") == "direct"
    assert _infer_platform("https://redgifs.com/watch/abc") == "redgifs"
    assert _infer_platform("https://www.tiktok.com/@u/video/1") == "tiktok"
    assert _infer_platform("https://example.com/video.mp4") == "direct"


async def test_router_sends_x_links_to_x_engine():
    for url in ("https://x.com/i/status/2095213879504601260", "https://twitter.com/someone/status/123?s=20"):
        pipeline = AsyncMock()
        client = _make_router(pipeline=pipeline)
        await _find_url_handler(client)(_FakeEvent(url, 1))
        pipeline.run.assert_awaited_once()
        _, kwargs = pipeline.run.call_args
        assert kwargs["url"] == url
        assert isinstance(kwargs["engine"], XEngine)
        assert kwargs["cache_key"] == compute_cache_key(x_cache_id(url), "x")


async def test_router_other_hosts_unchanged():
    for url, engine_type in (
        ("https://www.tiktok.com/@user/video/7123456789", TikTokEngine),
        ("https://redgifs.com/watch/silkyinconsequentialgodwit", RedGifsEngine),
    ):
        pipeline = AsyncMock()
        client = _make_router(pipeline=pipeline)
        await _find_url_handler(client)(_FakeEvent(url, 1))
        _, kwargs = pipeline.run.call_args
        assert isinstance(kwargs["engine"], engine_type)
