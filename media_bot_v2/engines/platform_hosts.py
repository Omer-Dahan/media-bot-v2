"""Single source of truth for the hosts the bot treats as known platforms."""

YOUTUBE_HOSTS = ("youtube.com", "youtu.be")
TIKTOK_HOSTS = ("tiktok.com", "douyin.com")
INSTAGRAM_HOSTS = ("instagram.com", "instagr.am")
FACEBOOK_HOSTS = ("facebook.com", "fb.com", "fb.watch", "fb.me")
REDDIT_HOSTS = ("reddit.com", "redd.it")
REDGIFS_HOSTS = ("redgifs.com",)
X_HOSTS = ("x.com", "twitter.com")

KNOWN_PLATFORM_HOSTS = (
    YOUTUBE_HOSTS
    + TIKTOK_HOSTS
    + INSTAGRAM_HOSTS
    + FACEBOOK_HOSTS
    + REDDIT_HOSTS
    + REDGIFS_HOSTS
    + X_HOSTS
)
