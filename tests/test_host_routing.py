import pytest

from media_bot_v2.engines.direct import DirectEngine


@pytest.mark.parametrize(
    "url",
    [
        "https://redd.it/abc123",
        "https://redgifs.com/watch/someclip",
        "https://www.redgifs.com/watch/foo",
        "https://x.com/user/status/123",
        "https://twitter.com/user/status/123",
    ],
)
def test_direct_engine_leaves_router_known_platforms_alone(url):
    assert DirectEngine().matches(url) is False


def test_direct_engine_still_matches_unknown_host():
    assert DirectEngine().matches("https://example.com/file.mp4") is True


@pytest.mark.parametrize(
    "url",
    ["https://media.redgifs.com/Foo.mp4", "https://v.redd.it/abc/DASH_720.mp4"],
)
def test_direct_engine_accepts_raw_media_hosts(url):
    assert DirectEngine().matches(url) is True


@pytest.mark.parametrize(
    ("matcher", "url"),
    [
        ("reddit", "https://www.reddit.com/r/test/comments/abc123/title/"),
        ("tiktok", "https://vm.tiktok.com/ZMabc/"),
        ("x", "https://mobile.twitter.com/user/status/123"),
    ],
)
def test_per_platform_matchers_use_shared_hosts(matcher, url):
    from media_bot_v2.engines.reddit import matches_reddit_url
    from media_bot_v2.engines.x_twitter import matches_x_url
    from media_bot_v2.providers.tikwm import matches_tiktok_url

    fn = {"reddit": matches_reddit_url, "tiktok": matches_tiktok_url, "x": matches_x_url}[matcher]
    assert fn(url) is True
