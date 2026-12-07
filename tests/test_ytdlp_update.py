import json
import subprocess
import sys
from importlib import metadata

from media_bot_v2.updates import ytdlp_update as u


def cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def test_versions_parsed(monkeypatch):
    monkeypatch.setattr(metadata, "version", lambda p: {"yt-dlp": "1.0", "yt-dlp-ejs": "0.2"}[p])
    assert u.installed_versions() == ("1.0", "0.2")


def test_missing_package_is_none(monkeypatch):
    def boom(p):
        raise metadata.PackageNotFoundError(p)

    monkeypatch.setattr(metadata, "version", boom)
    assert u.installed_versions() == (None, None)


def test_latest_parsed_and_network_failure(monkeypatch):
    class R:
        def __init__(self, v):
            self.v = v

        def read(self):
            return json.dumps({"info": {"version": self.v}}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(u.urllib.request, "urlopen", lambda url, timeout: R("9.9"))
    assert u.latest_versions() == ("9.9", "9.9")

    def fail(url, timeout):
        raise OSError("down")

    monkeypatch.setattr(u.urllib.request, "urlopen", fail)
    assert u.latest_versions() is None


def test_missing_uv_refused(monkeypatch):
    monkeypatch.delenv("UV_BIN", raising=False)
    monkeypatch.setattr(u.shutil, "which", lambda x: None)
    calls = []
    monkeypatch.setattr(u, "_run", lambda *a, **k: calls.append(a))
    res = u.update()
    assert not res.ok and "uv" in res.failure_reason
    assert calls == []


def _setup(monkeypatch, verify_ok, versions):
    monkeypatch.setattr(u, "resolve_uv", lambda c=None: "/bin/uv")
    monkeypatch.setattr(u, "installed_versions", lambda: versions.pop(0))
    monkeypatch.setattr(u, "verify", lambda: (verify_ok, "boom" if not verify_ok else "ok"))
    cmds = []
    monkeypatch.setattr(u, "_run", lambda cmd, timeout: cmds.append(cmd) or cp())
    return cmds


def test_install_command_and_success(monkeypatch):
    cmds = _setup(monkeypatch, True, [("1.0", "0.1"), ("2.0", "0.2")])
    res = u.update()
    assert res.ok and (res.new_ytdlp, res.new_ejs) == ("2.0", "0.2")
    assert (res.old_ytdlp, res.old_ejs) == ("1.0", "0.1")
    cmd = cmds[0]
    assert cmd[:6] == ["/bin/uv", "pip", "install", "--python", sys.executable, "-U"]
    assert "yt-dlp[default,curl-cffi]" in cmd
    assert "yt-dlp-ejs" in cmd and "bgutil-ytdlp-pot-provider" in cmd
    assert "sync" not in cmd and cmd[0] != "pip" and len(cmds) == 1


def test_verify_failure_rolls_back(monkeypatch):
    cmds = _setup(monkeypatch, False, [("1.0", "0.1"), ("2.0", "0.2"), ("1.0", "0.1")])
    res = u.update()
    assert not res.ok and res.rolled_back
    assert len(cmds) == 2
    assert "yt-dlp==1.0" in cmds[1] and "yt-dlp-ejs==0.1" in cmds[1]
    assert (res.new_ytdlp, res.new_ejs) == ("1.0", "0.1")
