import asyncio
from pathlib import Path
from unittest import mock

import pytest

from media_bot_v2.engines import redgifs
from media_bot_v2.engines.redgifs import RedGifsDownloadError, RedGifsEngine, matches_redgifs_url
from media_bot_v2.telegram import texts

MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 3000


class FakeResp:
    def __init__(self, status=200, json_data=None, body=b"", headers=None, url=""):
        self.status_code = status
        self._json = json_data
        self._body = body
        self.headers = headers or {}
        self.url = url
        self.is_redirect = False
        self.is_permanent_redirect = False

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(response=self)

    def iter_content(self, chunk_size=1):
        yield self._body

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


@pytest.fixture(autouse=True)
def _clean():
    redgifs._reset_token_cache()
    yield
    redgifs._reset_token_cache()


def _transport(calls, gif_status=200):
    gif = {
        "gif": {
            "userName": "someone",
            "urls": {
                "hd": "https://media.redgifs.com/SilkyInconsequentialGodwit.mp4",
                "sd": "https://media.redgifs.com/SilkyInconsequentialGodwit-mobile.mp4",
            },
        }
    }

    def fake(method, url, **kw):
        calls.append(url)
        if url.endswith("/auth/temporary"):
            return FakeResp(json_data={"token": "tok"})
        if "/gifs/" in url:
            return FakeResp(gif_status, gif if gif_status == 200 else {})
        return FakeResp(
            200,
            body=MP4,
            headers={"Content-Type": "video/mp4", "Content-Length": str(len(MP4))},
            url=url,
        )

    return fake


@pytest.mark.parametrize(
    "url",
    [
        "https://redgifs.com/watch/silkyinconsequentialgodwit",
        "https://www.redgifs.com/watch/silkyinconsequentialgodwit/",
        "https://www.redgifs.com/ifr/silkyinconsequentialgodwit",
        "https://redgifs.com/watch/silkyinconsequentialgodwit?utm_source=reddit",
    ],
)
def test_matches(url):
    assert matches_redgifs_url(url)


@pytest.mark.parametrize(
    "url",
    ["https://redgifs.com/", "https://evil.com/watch/abc", "https://i.redd.it/x.mp4", "https://notredgifs.com/watch/a"],
)
def test_no_match(url):
    assert not matches_redgifs_url(url)


def _run(url, tmp_path):
    return asyncio.run(RedGifsEngine(max_download_size=10_000_000).download(url, dest_dir=tmp_path))


def test_happy_path_and_token_cache(tmp_path):
    calls: list[str] = []
    url = "https://redgifs.com/watch/silkyinconsequentialgodwit"
    with (
        mock.patch("media_bot_v2.engines.ssrf_guard.assert_safe_url"),
        mock.patch("requests.request", side_effect=_transport(calls)),
    ):
        first = _run(url, tmp_path / "a")
        second = _run(url, tmp_path / "b")
    for result in (first, second):
        assert len(result.file_paths) == 1
        assert result.file_paths[0].endswith(".mp4")
        assert Path(result.file_paths[0]).read_bytes() == MP4
    assert sum(c.endswith("/auth/temporary") for c in calls) == 1
    assert sum("/gifs/" in c for c in calls) == 2


def test_unknown_id_is_hebrew_error(tmp_path):
    calls: list[str] = []
    with (
        mock.patch("media_bot_v2.engines.ssrf_guard.assert_safe_url"),
        mock.patch("requests.request", side_effect=_transport(calls, gif_status=404)),
        pytest.raises(RedGifsDownloadError) as info,
    ):
        _run("https://redgifs.com/watch/doesnotexist", tmp_path)
    assert str(info.value) == texts.REDGIFS_NOT_FOUND
