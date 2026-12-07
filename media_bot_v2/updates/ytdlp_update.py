"""Manual yt-dlp updater: a plain service module with no Telegram code.

Installs through ``uv pip install --python <sys.executable>`` only (never pip,
never ``uv sync``), verifies the result in a fresh subprocess and rolls back to
the previously installed versions when verification fails. It never restarts
the process; the caller decides what to do with the result.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from importlib import metadata

log = logging.getLogger(__name__)

PKG_YTDLP = "yt-dlp"
PKG_EJS = "yt-dlp-ejs"
INSTALL_SPECS = ["yt-dlp[default,curl-cffi]", PKG_EJS, "bgutil-ytdlp-pot-provider"]
PYPI_URL = "https://pypi.org/pypi/{}/json"
PYPI_TIMEOUT = 10
VERIFY_URL = "https://www.youtube.com/watch?v=BaW_jenozKc"
BAD_STDERR_MARKERS = (
    "n challenge solving failed",
    "addOnDisposeCallback",
    "This video is not available",
)
INSTALL_TIMEOUT = 600
VERIFY_TIMEOUT = 180

_VERIFY_SCRIPT = """
import sys, json
import yt_dlp
opts = {"simulate": True, "quiet": True, "no_warnings": False, "skip_download": True}
with yt_dlp.YoutubeDL(opts) as ydl:
    info = ydl.extract_info(sys.argv[1], download=False)
print(json.dumps({"formats": len((info or {}).get("formats") or [])}))
"""


@dataclass
class UpdateResult:
    ok: bool
    old_ytdlp: str | None = None
    old_ejs: str | None = None
    new_ytdlp: str | None = None
    new_ejs: str | None = None
    output: str = ""
    failure_reason: str | None = None
    rolled_back: bool = False
    steps: list[str] = field(default_factory=list)


def _version(pkg: str) -> str | None:
    try:
        return metadata.version(pkg)
    except metadata.PackageNotFoundError:
        return None


def installed_versions() -> tuple[str | None, str | None]:
    """(yt-dlp, yt-dlp-ejs) installed versions from package metadata."""
    return _version(PKG_YTDLP), _version(PKG_EJS)


def _pypi_latest(pkg: str) -> str:
    with urllib.request.urlopen(PYPI_URL.format(pkg), timeout=PYPI_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    version = data["info"]["version"]
    if not isinstance(version, str) or not version:
        raise ValueError("bad version")
    return version


def latest_versions() -> tuple[str, str] | None:
    """Latest (yt-dlp, yt-dlp-ejs) from PyPI, or None on any failure."""
    try:
        return _pypi_latest(PKG_YTDLP), _pypi_latest(PKG_EJS)
    except Exception:
        log.warning("PyPI version lookup failed", exc_info=True)
        return None


def resolve_uv(configured: str | None = None) -> str | None:
    """uv binary: explicit setting, then UV_BIN env, then PATH."""
    candidate = configured or os.environ.get("UV_BIN")
    if candidate:
        return candidate if shutil.which(candidate) else None
    return shutil.which("uv")


def build_install_command(uv: str, specs: list[str] | None = None) -> list[str]:
    return [uv, "pip", "install", "--python", sys.executable, "-U", *(specs or INSTALL_SPECS)]


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, check=False
    )


def _log_proc(label: str, cmd: list[str], proc: subprocess.CompletedProcess[str]) -> str:
    return (
        f"$ {' '.join(cmd)}\n[{label}] rc={proc.returncode}\n"
        f"{proc.stdout or ''}{proc.stderr or ''}\n"
    )


def verify() -> tuple[bool, str]:
    """Run a simulated YouTube extraction in a fresh subprocess."""
    cmd = [sys.executable, "-c", _VERIFY_SCRIPT, VERIFY_URL]
    try:
        proc = _run(cmd, VERIFY_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        return False, f"verification could not run: {exc}"
    text = _log_proc("verify", cmd[:1] + ["-c", "<verify>"], proc)
    stderr = proc.stderr or ""
    for marker in BAD_STDERR_MARKERS:
        if marker in stderr:
            return False, f"verification stderr contains {marker!r}"
    if proc.returncode != 0:
        return False, f"verification exited with {proc.returncode}"
    try:
        formats = json.loads((proc.stdout or "").strip().splitlines()[-1])["formats"]
    except Exception:  # noqa: BLE001
        return False, "verification output unparsable"
    if not formats:
        return False, "verification returned no formats"
    return True, text


def update(uv_bin: str | None = None) -> UpdateResult:
    """Upgrade yt-dlp and friends; verify; roll back on failure. Thread-safe."""
    old_y, old_e = installed_versions()
    res = UpdateResult(ok=False, old_ytdlp=old_y, old_ejs=old_e)
    uv = resolve_uv(uv_bin)
    if uv is None:
        res.failure_reason = "uv binary not found; refusing to update"
        return res

    cmd = build_install_command(uv)
    try:
        proc = _run(cmd, INSTALL_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        res.failure_reason = f"install failed to run: {exc}"
        return res
    res.output += _log_proc("install", cmd, proc)
    if proc.returncode != 0:
        res.failure_reason = f"install exited with {proc.returncode}"
        return res

    res.new_ytdlp, res.new_ejs = installed_versions()
    ok, detail = verify()
    res.output += detail if not ok else ""
    if ok:
        res.ok = True
        return res

    res.failure_reason = detail
    if old_y and old_e:
        rb = build_install_command(uv, [f"{PKG_YTDLP}=={old_y}", f"{PKG_EJS}=={old_e}"])
        try:
            rproc = _run(rb, INSTALL_TIMEOUT)
            res.output += _log_proc("rollback", rb, rproc)
            res.rolled_back = True
            if rproc.returncode != 0:
                res.failure_reason += f"; rollback exited with {rproc.returncode}"
        except Exception as exc:  # noqa: BLE001
            res.failure_reason += f"; rollback failed to run: {exc}"
    else:
        res.failure_reason += "; old versions unknown, rollback skipped"
    res.new_ytdlp, res.new_ejs = installed_versions()
    return res
