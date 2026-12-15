"""Tests for RedditEngine: URL matching, ID extraction, no-network download
flow (HLS/fallback/crosspost), error classification, and token caching.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from media_bot_v2.engines import reddit as reddit_engine
from media_bot_v2.engines.base import DownloadResult
from media_bot_v2.engines.direct import DirectEngine
from media_bot_v2.engines.reddit import (
    REDDIT_HOSTS,
    RedditDownloadError,
    RedditEngine,
    extract_reddit_id,
    matches_reddit_url,
)
from media_bot_v2.telegram import texts

# --- URL matching ---


@pytest.mark.parametrize(
    "url",
    [
        "https://www.reddit.com/r/videos/comments/abc123/some_title/",
        "https://reddit.com/r/videos/comments/abc123",
        "https://old.reddit.com/r/videos/comments/abc123/some_title/",
        "https://reddit.com/comments/abc123",
        "https://redd.it/abc123",
        "https://v.redd.it/abc123",
    ],
)
def test_matches_reddit_url_valid(url: str):
    assert matches_reddit_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://www.reddit.com/r/pics",
        "https://www.reddit.com/r/pics/",
        "https://www.reddit.com/user/someuser",
        "https://www.reddit.com/search?q=cats",
        "https://notreddit.com/r/videos/comments/abc123",
        "not-a-valid-url",
        "",
    ],
)
def test_matches_reddit_url_invalid(url: str):
    assert matches_reddit_url(url) is False


@pytest.mark.parametrize(
    "url,expected_id",
    [
        ("https://www.reddit.com/r/videos/comments/abc123/some_title/", "abc123"),
        ("https://reddit.com/comments/abc123", "abc123"),
        ("https://redd.it/abc123", "abc123"),
        ("https://v.redd.it/abc123", "abc123"),
        ("https://www.reddit.com/r/pics", None),
    ],
)
def test_extract_reddit_id(url: str, expected_id: str | None):
    assert extract_reddit_id(url) == expected_id


def test_reddit_hosts_tuple():
    assert REDDIT_HOSTS == ("reddit.com", "redd.it")


@pytest.mark.parametrize(
    "url",
    [
        "https://v.redd.it/abc123/DASH_720.mp4",
        "https://i.redd.it/abc123.jpg",
    ],
)
def test_matches_reddit_url_rejects_direct_media(url: str):
    assert matches_reddit_url(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "https://v.redd.it/abc123/DASH_720.mp4",
        "https://i.redd.it/abc123.jpg",
    ],
)
def test_direct_engine_matches_reddit_media_urls(url: str):
    engine = DirectEngine(max_download_size=4 * 1024 * 1024 * 1024)
    assert engine.matches(url) is True


def test_matches_reddit_url_post_url_still_true():
    assert matches_reddit_url("https://www.reddit.com/r/videos/comments/abc123/slug/") is True
    assert matches_reddit_url("https://redd.it/abc123") is True


# --- helpers ---


def _run(coro):
    return asyncio.run(coro)


def _post_data(
    *,
    title: str = "a reddit video",
    hls_url: str | None = "https://v.redd.it/abc123/HLSPlaylist.m3u8",
    fallback_url: str | None = None,
    crosspost: list | None = None,
    no_video: bool = False,
) -> dict:
    data: dict = {"title": title}
    if crosspost is not None:
        data["crosspost_parent_list"] = crosspost
    if no_video:
        return data
    video: dict = {}
    if hls_url:
        video["hls_url"] = hls_url
    if fallback_url:
        video["fallback_url"] = fallback_url
    data["secure_media"] = {"reddit_video": video}
    return data


@pytest.fixture(autouse=True)
def _reset_token_cache():
    reddit_engine._cached_token = None
    reddit_engine._cached_token_expiry = 0.0
    yield
    reddit_engine._cached_token = None
    reddit_engine._cached_token_expiry = 0.0


def _engine(**overrides) -> RedditEngine:
    kwargs = {
        "max_download_size": 4 * 1024 * 1024 * 1024,
        "client_id": "id",
        "client_secret": "secret",
    }
    kwargs.update(overrides)
    return RedditEngine(**kwargs)


# --- no credentials ---


def test_no_credentials_goes_keyless_not_oauth(tmp_path: Path):
    engine = RedditEngine(max_download_size=4 * 1024 * 1024 * 1024, client_id=None, client_secret=None)
    engine._client_id = engine._client_secret = None
    out = tmp_path / "v.mp4"
    out.write_bytes(b"data")
    with (
        patch.object(reddit_engine, "_fetch_access_token") as tok,
        patch.object(reddit_engine, "_fetch_post") as oauth_fetch,
        patch.object(reddit_engine, "_fetch_post_keyless", return_value=_post_data()) as keyless,
        patch.object(reddit_engine, "download_hls") as dl,
    ):
        dl.return_value = DownloadResult(file_paths=[str(out)], title="x")
        _run(engine.download("https://redd.it/abc123", dest_dir=tmp_path))
    tok.assert_not_called()
    oauth_fetch.assert_not_called()
    keyless.assert_called_once()


# --- hls_url path ---


def test_hls_url_present_downloads_via_hls(tmp_path: Path):
    engine = _engine(max_height=480)
    post = _post_data(hls_url="https://v.redd.it/abc123/HLSPlaylist.m3u8")

    output_path = tmp_path / "hls-download.mp4"
    output_path.write_bytes(b"data")

    with (
        patch.object(reddit_engine, "_fetch_access_token", return_value=("tok", 3600.0)),
        patch.object(reddit_engine, "_fetch_post", return_value=post) as mock_fetch_post,
        patch.object(reddit_engine, "download_hls") as mock_download_hls,
    ):
        mock_download_hls.return_value = DownloadResult(file_paths=[str(output_path)], title="x")
        result = _run(engine.download("https://redd.it/abc123", dest_dir=tmp_path))

    mock_download_hls.assert_called_once()
    call_args, call_kwargs = mock_download_hls.call_args
    assert call_args[0] == "https://v.redd.it/abc123/HLSPlaylist.m3u8"
    assert call_kwargs["max_height"] == 480
    assert result.file_paths
    assert result.title == "a reddit video"
    mock_fetch_post.assert_called_once()


# --- fallback_url path ---


def test_fallback_url_used_when_hls_absent(tmp_path: Path):
    engine = _engine()
    post = _post_data(hls_url=None, fallback_url="https://v.redd.it/abc123/DASH_480.mp4")

    def fake_stream_download(self, url, dest_path, cancel_token):
        dest_path.write_bytes(b"video-bytes")

    with (
        patch.object(reddit_engine, "_fetch_access_token", return_value=("tok", 3600.0)),
        patch.object(reddit_engine, "_fetch_post", return_value=post),
        patch.object(RedditEngine, "_stream_download", fake_stream_download),
        patch.object(RedditEngine, "_probe_audio_url", return_value=False),
    ):
        result = _run(engine.download("https://redd.it/abc123", dest_dir=tmp_path))

    assert result.file_paths
    assert Path(result.file_paths[0]).exists()


# --- crosspost ---


def test_crosspost_uses_parent_video_outer_title(tmp_path: Path):
    engine = _engine()
    parent = _post_data(title="parent title", hls_url="https://v.redd.it/parent123/HLSPlaylist.m3u8")
    post = _post_data(title="outer crosspost title", hls_url=None, crosspost=[parent])

    output_path = tmp_path / "hls-download.mp4"
    output_path.write_bytes(b"data")

    with (
        patch.object(reddit_engine, "_fetch_access_token", return_value=("tok", 3600.0)),
        patch.object(reddit_engine, "_fetch_post", return_value=post),
        patch.object(reddit_engine, "download_hls") as mock_download_hls,
    ):
        mock_download_hls.return_value = DownloadResult(file_paths=[str(output_path)], title="x")
        result = _run(engine.download("https://redd.it/abc123", dest_dir=tmp_path))

    mock_download_hls.assert_called_once()
    assert mock_download_hls.call_args[0][0] == "https://v.redd.it/parent123/HLSPlaylist.m3u8"
    assert result.title == "outer crosspost title"


# --- no video ---


def test_no_video_raises_no_video_error(tmp_path: Path):
    engine = _engine()
    post = _post_data(no_video=True)

    with (
        patch.object(reddit_engine, "_fetch_access_token", return_value=("tok", 3600.0)),
        patch.object(reddit_engine, "_fetch_post", return_value=post),
    ):
        with pytest.raises(RedditDownloadError) as exc_info:
            _run(engine.download("https://redd.it/abc123", dest_dir=tmp_path))
        assert str(exc_info.value) == texts.REDDIT_NO_VIDEO


# --- _fetch_post error classification ---


class _FakeResponse:
    def __init__(self, status_code: int, json_data=None):
        self.status_code = status_code
        self._json_data = json_data

    def json(self):
        return self._json_data


def test_fetch_post_403_private_or_login():
    with patch("requests.get", return_value=_FakeResponse(403)):
        with pytest.raises(RedditDownloadError) as exc_info:
            reddit_engine._fetch_post("abc123", "tok", "ua", 10, False)
        assert str(exc_info.value) == texts.REDDIT_PRIVATE_OR_LOGIN


def test_fetch_post_404_not_found():
    with patch("requests.get", return_value=_FakeResponse(404)):
        with pytest.raises(RedditDownloadError) as exc_info:
            reddit_engine._fetch_post("abc123", "tok", "ua", 10, False)
        assert str(exc_info.value) == texts.REDDIT_NOT_FOUND


def test_fetch_post_429_rate_limited():
    with patch("requests.get", return_value=_FakeResponse(429)):
        with pytest.raises(RedditDownloadError) as exc_info:
            reddit_engine._fetch_post("abc123", "tok", "ua", 10, False)
        assert str(exc_info.value) == texts.REDDIT_RATE_LIMITED


# --- token caching ---


def test_token_is_cached_across_downloads(tmp_path: Path):
    engine = _engine()
    post = _post_data(hls_url="https://v.redd.it/abc123/HLSPlaylist.m3u8")
    output_path = tmp_path / "hls-download.mp4"
    output_path.write_bytes(b"data")

    with (
        patch.object(
            reddit_engine, "_fetch_access_token", return_value=("tok", 3600.0)
        ) as mock_fetch_token,
        patch.object(reddit_engine, "_fetch_post", return_value=post),
        patch.object(reddit_engine, "download_hls") as mock_download_hls,
    ):
        mock_download_hls.return_value = DownloadResult(file_paths=[str(output_path)], title="x")
        _run(engine.download("https://redd.it/abc123", dest_dir=tmp_path))
        output_path.write_bytes(b"data")
        _run(engine.download("https://redd.it/abc123", dest_dir=tmp_path))

    mock_fetch_token.assert_called_once()


# --- share links (/r/<sub>/s/<id>) ---

SHARE_URL = "https://www.reddit.com/r/daddyslittlegirlz/s/NqHM5cDjYk"


class _Resp:
    def __init__(self, status: int, location: str | None = None):
        self.status_code = status
        self.headers = {"Location": location} if location else {}


def test_share_url_matches_but_has_no_id():
    assert reddit_engine.matches_reddit_url(SHARE_URL) is True
    assert reddit_engine.is_reddit_share_url(SHARE_URL) is True
    assert reddit_engine.extract_reddit_id(SHARE_URL) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://www.reddit.com/r/videos/comments/abc123/t/",
        "https://reddit.com/comments/abc123",
        "https://redd.it/abc123",
    ],
)
def test_old_forms_still_match_and_are_not_share(url: str):
    assert reddit_engine.matches_reddit_url(url) is True
    assert reddit_engine.is_reddit_share_url(url) is False


@pytest.mark.parametrize(
    "url",
    ["https://i.redd.it/abc123.jpg", "https://v.redd.it/abc123/DASH_720.mp4"],
)
def test_direct_media_not_matched_by_reddit(url: str):
    assert reddit_engine.matches_reddit_url(url) is False


def test_share_url_resolves_to_post_id():
    loc = "https://www.reddit.com/r/daddyslittlegirlz/comments/1abcde/title/?share_id=x"
    with patch.object(reddit_engine.requests, "get", return_value=_Resp(302, loc)) as g:
        out = reddit_engine.resolve_reddit_share_url(SHARE_URL, "tok", "ua", 5, False)
    assert reddit_engine.extract_reddit_id(out) == "1abcde"
    assert g.call_args.args[0] == "https://oauth.reddit.com/r/daddyslittlegirlz/s/NqHM5cDjYk"
    assert g.call_args.kwargs["allow_redirects"] is False


def test_share_redirect_off_reddit_is_rejected():
    with (
        patch.object(reddit_engine.requests, "get", return_value=_Resp(302, "https://evil.example/x")),
        pytest.raises(RedditDownloadError),
    ):
        reddit_engine.resolve_reddit_share_url(SHARE_URL, "tok", "ua", 5, False)


def test_share_download_uses_resolved_post_id(tmp_path: Path):
    engine = _engine()
    out = tmp_path / "v.mp4"
    out.write_bytes(b"data")
    loc = "https://www.reddit.com/r/daddyslittlegirlz/comments/1abcde/title/"
    with (
        patch.object(reddit_engine, "_fetch_access_token", return_value=("tok", 3600.0)),
        patch.object(reddit_engine.requests, "get", return_value=_Resp(302, loc)),
        patch.object(reddit_engine, "_fetch_post", return_value=_post_data()) as fp,
        patch.object(reddit_engine, "download_hls") as dl,
    ):
        dl.return_value = DownloadResult(file_paths=[str(out)], title="x")
        _run(engine.download(SHARE_URL, dest_dir=tmp_path))
    assert fp.call_args.args[0] == "1abcde"


# --- keyless mode (Arctic Shift, anonymous share links, RedGIFs) ---


class _JsonResp:
    def __init__(self, status: int, payload=None):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


def _keyless_engine() -> RedditEngine:
    eng = RedditEngine(max_download_size=4 * 1024 * 1024 * 1024)
    eng._client_id = eng._client_secret = None
    return eng


def test_keyless_share_resolves_301_with_browser_ua():
    loc = "https://www.reddit.com/r/daddyslittlegirlz/comments/1abcde/title/?share_id=x"
    with patch.object(reddit_engine.requests, "head", return_value=_Resp(301, loc)) as h:
        out = reddit_engine.resolve_reddit_share_url_keyless(SHARE_URL, 5, False)
    assert reddit_engine.extract_reddit_id(out) == "1abcde"
    assert h.call_args.args[0] == "https://www.reddit.com/r/daddyslittlegirlz/s/NqHM5cDjYk"
    assert "Chrome/" in h.call_args.kwargs["headers"]["User-Agent"]
    assert h.call_args.kwargs["allow_redirects"] is False


def test_keyless_share_rejects_off_reddit_redirect():
    with (
        patch.object(reddit_engine.requests, "head", return_value=_Resp(301, "https://evil.example/x")),
        pytest.raises(RedditDownloadError),
    ):
        reddit_engine.resolve_reddit_share_url_keyless(SHARE_URL, 5, False)


def test_engine_resolve_share_url_keyless_when_unconfigured():
    loc = "https://www.reddit.com/r/s/comments/1abcde/t/"
    with patch.object(reddit_engine.requests, "head", return_value=_Resp(301, loc)):
        assert _keyless_engine().resolve_share_url(SHARE_URL) == loc


def test_keyless_fetch_post_parses_archive_payload():
    with patch.object(reddit_engine.requests, "get", return_value=_JsonResp(200, {"data": [{"title": "t"}]})) as g:
        assert reddit_engine._fetch_post_keyless("abc123", 5) == {"title": "t"}
    assert g.call_args.kwargs["params"] == {"ids": "abc123"}


def test_keyless_fetch_post_unreachable_and_missing():
    with (
        patch.object(reddit_engine.time, "sleep"),
        patch.object(reddit_engine.requests, "get", side_effect=reddit_engine.requests.ConnectionError()),
        pytest.raises(RedditDownloadError) as e,
    ):
        reddit_engine._fetch_post_keyless("abc123", 5)
    assert str(e.value) == texts.REDDIT_ARCHIVE_UNREACHABLE
    with (
        patch.object(reddit_engine.requests, "get", return_value=_JsonResp(200, {"data": []})),
        pytest.raises(RedditDownloadError) as e,
    ):
        reddit_engine._fetch_post_keyless("abc123", 5)
    assert str(e.value) == texts.REDDIT_NOT_FOUND


def test_keyless_native_video_hls_path(tmp_path: Path):
    out = tmp_path / "hls.mp4"
    out.write_bytes(b"data")
    archive = {"data": [_post_data(title="native")]}
    with (
        patch.object(reddit_engine.requests, "get", return_value=_JsonResp(200, archive)),
        patch.object(reddit_engine, "download_hls") as dl,
    ):
        dl.return_value = DownloadResult(file_paths=[str(out)], title="x")
        result = _run(_keyless_engine().download("https://redd.it/abc123", dest_dir=tmp_path))
    assert dl.call_args[0][0] == "https://v.redd.it/abc123/HLSPlaylist.m3u8"
    assert result.title == "native"


def test_keyless_native_video_fallback_path(tmp_path: Path):
    post = _post_data(hls_url=None, fallback_url="https://v.redd.it/abc123/CMAF_360.mp4?source=fallback")

    def fake_stream(self, url, dest_path, cancel_token):
        dest_path.write_bytes(b"video")

    with (
        patch.object(reddit_engine.requests, "get", return_value=_JsonResp(200, {"data": [post]})),
        patch.object(RedditEngine, "_stream_download", fake_stream),
        patch.object(RedditEngine, "_probe_audio_url", return_value=False),
    ):
        result = _run(_keyless_engine().download("https://redd.it/abc123", dest_dir=tmp_path))
    assert Path(result.file_paths[0]).exists()


def test_redgifs_post_uses_redgifs_path(tmp_path: Path):
    post = _post_data(no_video=True)
    post["url"] = "https://redgifs.com/watch/silkyinconsequentialgodwit"
    out = tmp_path / "gif.mp4"
    out.write_bytes(b"data")
    with (
        patch.object(reddit_engine.requests, "get", return_value=_JsonResp(200, {"data": [post]})),
        patch.object(reddit_engine, "_redgifs_download_sync") as rg,
    ):
        rg.return_value = DownloadResult(file_paths=[str(out)], title="gifid")
        result = _run(_keyless_engine().download("https://redd.it/abc123", dest_dir=tmp_path))
    assert rg.call_args[0][0] == post["url"]
    assert result.title == "a reddit video"


def test_redgifs_url_in_crosspost_parent(tmp_path: Path):
    parent = _post_data(no_video=True)
    parent["url_overridden_by_dest"] = "https://www.redgifs.com/watch/abc"
    post = _post_data(no_video=True, crosspost=[parent])
    out = tmp_path / "gif.mp4"
    out.write_bytes(b"data")
    with (
        patch.object(reddit_engine.requests, "get", return_value=_JsonResp(200, {"data": [post]})),
        patch.object(reddit_engine, "_redgifs_download_sync") as rg,
    ):
        rg.return_value = DownloadResult(file_paths=[str(out)], title="g")
        _run(_keyless_engine().download("https://redd.it/abc123", dest_dir=tmp_path))
    assert rg.call_args[0][0] == "https://www.redgifs.com/watch/abc"


def test_keyless_gallery_post_still_no_video(tmp_path: Path):
    post = _post_data(no_video=True)
    post["is_gallery"] = True
    post["url"] = "https://www.reddit.com/gallery/abc123"
    with (
        patch.object(reddit_engine.requests, "get", return_value=_JsonResp(200, {"data": [post]})),
        pytest.raises(RedditDownloadError) as e,
    ):
        _run(_keyless_engine().download("https://redd.it/abc123", dest_dir=tmp_path))
    assert str(e.value) == texts.REDDIT_NO_VIDEO


def test_configured_credentials_use_oauth_not_keyless(tmp_path: Path):
    out = tmp_path / "v.mp4"
    out.write_bytes(b"data")
    with (
        patch.object(reddit_engine, "_fetch_access_token", return_value=("tok", 3600.0)) as tok,
        patch.object(reddit_engine, "_fetch_post", return_value=_post_data()) as oauth_fetch,
        patch.object(reddit_engine, "_fetch_post_keyless") as keyless,
        patch.object(reddit_engine, "download_hls") as dl,
    ):
        dl.return_value = DownloadResult(file_paths=[str(out)], title="x")
        _run(_engine().download("https://redd.it/abc123", dest_dir=tmp_path))
    tok.assert_called_once()
    oauth_fetch.assert_called_once()
    keyless.assert_not_called()


class _TextResp(_JsonResp):
    def __init__(self, status: int, payload=None, text: str = ""):
        super().__init__(status, payload)
        self.text = text


_COLD_422 = _TextResp(422, None, '{"data":null,"error":"Timeout. Maybe slow down a bit"}')


def test_keyless_retries_archive_422_timeout_then_succeeds(caplog):
    ok = _JsonResp(200, {"data": [{"title": "t"}]})
    with (
        patch.object(reddit_engine.time, "sleep") as slept,
        patch.object(reddit_engine.requests, "get", side_effect=[_COLD_422, ok]) as g,
        caplog.at_level("WARNING"),
    ):
        assert reddit_engine._fetch_post_keyless("abc123") == {"title": "t"}
    assert g.call_count == 2
    assert slept.call_count == 1
    assert "422" in caplog.text and "slow down" in caplog.text


def test_keyless_three_failures_give_archive_unreachable():
    with (
        patch.object(reddit_engine.time, "sleep"),
        patch.object(reddit_engine.requests, "get", return_value=_COLD_422) as g,
        pytest.raises(RedditDownloadError) as e,
    ):
        reddit_engine._fetch_post_keyless("abc123")
    assert g.call_count == 3
    assert str(e.value) == texts.REDDIT_ARCHIVE_UNREACHABLE


def test_keyless_404_is_not_retried():
    with (
        patch.object(reddit_engine.time, "sleep") as slept,
        patch.object(reddit_engine.requests, "get", return_value=_TextResp(404, None, "nope")) as g,
        pytest.raises(RedditDownloadError) as e,
    ):
        reddit_engine._fetch_post_keyless("abc123")
    assert g.call_count == 1
    slept.assert_not_called()
    assert str(e.value) == texts.REDDIT_NOT_FOUND
