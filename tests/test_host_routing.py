import pytest

from media_bot_v2.engines.direct import DirectEngine


@pytest.mark.parametrize(
    "url",
    [
        "https://redd.it/abc123",
        "https://redgifs.com/watch/someclip",
        "https://x.com/user/status/123",
        "https://twitter.com/user/status/123",
    ],
)
def test_direct_engine_leaves_router_known_platforms_alone(url):
    assert DirectEngine().matches(url) is False


def test_direct_engine_still_matches_unknown_host():
    assert DirectEngine().matches("https://example.com/file.mp4") is True
