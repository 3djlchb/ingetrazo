# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 IngeTrazo contributors.
"""Finding — and, only when the user agrees, downloading — FFmpeg.

FFmpeg turns the rendered frames into an MP4. It is free software
(LGPL/GPL); the official site does not ship binaries, it links builders,
and these are the ones used: BtbN for Windows and Linux, Evermeet for
macOS. The search order is: a binary the user picked, ``ffmpeg`` on the
PATH (or in the usual folders a desktop launcher leaves off it), the one
downloaded earlier.

Downloads go to the user's own folder (``…/ingetrazo/tools/ffmpeg``): the
app's folder is read-only once installed (Program Files, a Flatpak, an
AppImage), and writing there is what the stand-alone plugin did.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

FFMPEG_OFFICIAL_DOWNLOAD_PAGE = "https://ffmpeg.org/download.html"
BTBN_BASE = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
#: The assets of BtbN's «latest» release: the release builds carry their
#: version in the name (``ffmpeg-n9.1-latest-linux64-gpl-9.1.tar.xz``) and
#: that name changes with every FFmpeg release — the n9.0 one the panel
#: asked for was gone (404) and nothing could be downloaded.
BTBN_RELEASE_API = "https://api.github.com/repos/BtbN/FFmpeg-Builds/releases/tags/latest"
EVERMEET_RELEASE_ZIP = "https://evermeet.cx/ffmpeg/getrelease/zip"

#: QSettings key of an ffmpeg executable the user picked by hand.
SETTINGS_KEY = "animation/ffmpeg_path"


class FFmpegError(RuntimeError):
    pass


def ffmpeg_env() -> dict:
    """The environment ffmpeg runs in: the user's, not the bundle's. The
    Linux packages (AppImage, .deb, tarball) are PyInstaller bundles whose
    ``LD_LIBRARY_PATH`` points at IngeTrazo's own libraries; a system
    ffmpeg that inherits it can load those instead of its own and fail to
    start. Same cure as Blender's (``core.render_blender.clean_env``)."""
    from core.render_blender import clean_env
    return clean_env()


#: path → whether ``ffmpeg -version`` answered (asked once per session).
_RUNS: dict = {}


def ffmpeg_runs(path: str) -> bool:
    """Whether the executable at ``path`` starts and answers ``-version``."""
    key = str(path)
    if key not in _RUNS:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            done = subprocess.run([key, "-version"], env=ffmpeg_env(),
                                  stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT,
                                  timeout=15, creationflags=flags)
            _RUNS[key] = done.returncode == 0 and b"ffmpeg" in done.stdout.lower()
        except (OSError, subprocess.SubprocessError, ValueError):
            _RUNS[key] = False
    return _RUNS[key]


def _usual_dirs() -> list:
    """Where an installed ffmpeg lives although the PATH a desktop
    launcher hands the app may not list it: ``~/.local/bin`` and the Snap
    and Homebrew folders are only added by a login shell."""
    if os.name == "nt":
        return []
    home = Path.home()
    return [home / ".local" / "bin", home / "bin", Path("/usr/local/bin"),
            Path("/usr/bin"), Path("/snap/bin"), Path("/opt/homebrew/bin"),
            Path("/home/linuxbrew/.linuxbrew/bin"), Path("/opt/local/bin")]


def system_ffmpeg() -> str | None:
    """An installed ffmpeg that actually starts: the PATH's first, then the
    usual folders. One that is there but does not run is skipped, rather
    than reported as found and failing at the end of a render."""
    seen = set()
    candidates = [shutil.which("ffmpeg")]
    candidates += [str(d / binary_name()) for d in _usual_dirs()]
    for raw in candidates:
        if not raw:
            continue
        try:
            path = Path(raw)
            if not path.is_file() or not os.access(path, os.X_OK):
                continue
            real = str(path.resolve())
        except OSError:
            continue
        if real in seen:
            continue
        seen.add(real)
        if ffmpeg_runs(str(path)):
            return str(path)
    return None


def _machine() -> str:
    aliases = {"amd64": "x86_64", "x64": "x86_64", "x86-64": "x86_64",
               "aarch64": "arm64", "armv8": "arm64"}
    return aliases.get(platform.machine().lower(), platform.machine().lower())


def _platform_key() -> str:
    system = platform.system().lower()
    if system == "windows":
        return "windows"
    if system == "linux":
        return "linux"
    if system == "darwin":
        return "macos"
    raise FFmpegError(f"Unsupported operating system: {platform.system()}")


def default_install_dir() -> Path:
    """``…/ingetrazo/tools/ffmpeg`` beside the user's plugin folder."""
    from core.extensions import user_plugins_dir
    return user_plugins_dir().parent / "tools" / "ffmpeg"


def binary_name() -> str:
    return "ffmpeg.exe" if _platform_key() == "windows" else "ffmpeg"


def _btbn_target() -> tuple[str, str] | None:
    """BtbN's name for this platform and its archive type, or None."""
    system, machine = _platform_key(), _machine()
    if system == "windows" and machine in {"x86_64", "arm64"}:
        return ("win64" if machine == "x86_64" else "winarm64"), "zip"
    if system == "linux" and machine in {"x86_64", "arm64"}:
        return ("linux64" if machine == "x86_64" else "linuxarm64"), "tar.xz"
    return None


def pick_btbn_asset(names, target: str, archive_type: str) -> str | None:
    """The newest release build for ``target`` among BtbN's asset
    ``names`` (``ffmpeg-n9.1-latest-linux64-gpl-9.1.tar.xz``): the GPL one
    (it has x264/x265), static (not «shared»)."""
    ext = re.escape("." + archive_type)
    pattern = re.compile(r"^ffmpeg-n(\d+)\.(\d+)-latest-" + re.escape(target)
                         + r"-gpl-[\d.]+" + ext + r"$")
    best = None
    for name in names:
        m = pattern.match(str(name))
        if m:
            version = (int(m.group(1)), int(m.group(2)))
            if best is None or version > best[0]:
                best = (version, str(name))
    return best[1] if best else None


def _btbn_asset_names() -> list:
    from core.tls import https_context
    req = urllib.request.Request(BTBN_RELEASE_API, headers={
        "User-Agent": "IngeTrazo-Animation",
        "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30, context=https_context()) as r:
        data = json.loads(r.read().decode("utf-8"))
    return [a.get("name", "") for a in data.get("assets", []) if isinstance(a, dict)]


def ffmpeg_download_spec(asset_names=None) -> tuple[str, str]:
    """The URL to download and its archive type. On Windows and Linux the
    newest release build is looked up in BtbN's «latest» release; if that
    cannot be asked (no network to the API, its rate limit), the
    ``master-latest`` build, whose name never changes."""
    system, machine = _platform_key(), _machine()
    target = _btbn_target()
    if target is not None:
        name, archive_type = target
        if asset_names is None:
            try:
                asset_names = _btbn_asset_names()
            except Exception:  # noqa: BLE001 — the fixed name below still works
                asset_names = []
        asset = (pick_btbn_asset(asset_names, name, archive_type)
                 or f"ffmpeg-master-latest-{name}-gpl.{archive_type}")
        return BTBN_BASE + asset, archive_type
    if system == "macos" and machine in {"x86_64", "arm64"}:
        # Evermeet builds for Intel; Apple Silicon runs it through Rosetta.
        return EVERMEET_RELEASE_ZIP, "zip"
    raise FFmpegError(f"Unsupported architecture: {system}/{machine}")


def picked_ffmpeg() -> str | None:
    """The executable the user picked with «Choose…», when it still exists."""
    try:
        from PySide6.QtCore import QSettings
        raw = str(QSettings().value(SETTINGS_KEY, "") or "").strip()
    except Exception:  # noqa: BLE001 — no settings, no pick
        return None
    return raw if raw and Path(raw).is_file() else None


def remember_ffmpeg(path: str | None) -> None:
    from PySide6.QtCore import QSettings
    QSettings().setValue(SETTINGS_KEY, str(path or ""))


class FFmpegManager:
    def __init__(self, install_dir: Path | None = None):
        # Nothing is created here: building the panel must never touch the
        # disk (a read-only install crashed on the plugin's own mkdir).
        self.install_dir = Path(install_dir) if install_dir else default_install_dir()

    def find(self) -> str | None:
        for candidate in (picked_ffmpeg(), system_ffmpeg()):
            if candidate:
                return candidate
        local = self.install_location()
        return str(local) if local.is_file() else None

    def install_location(self) -> Path:
        return self.install_dir / binary_name()

    def download_and_install(self, progress=None) -> str:
        url, archive_type = ffmpeg_download_spec()

        def report(p, msg):
            if progress:
                progress(p, msg)
        report(0, "FFmpeg…")
        with tempfile.TemporaryDirectory(prefix="igz_ffmpeg_") as temp:
            temp_dir = Path(temp)
            suffix = ".zip" if archive_type == "zip" else ".tar.xz"
            archive = temp_dir / ("package" + suffix)
            req = urllib.request.Request(url, headers={"User-Agent": "IngeTrazo-Animation"})
            try:
                # The app's verifying context: inside the bundles Python
                # does not find the system's certificates by itself.
                from core.tls import https_context
                with urllib.request.urlopen(req, timeout=90,
                                            context=https_context()) as response:
                    total = int(response.headers.get("Content-Length", "0") or 0)
                    done = 0
                    with archive.open("wb") as dst:
                        while True:
                            chunk = response.read(1024 * 1024)
                            if not chunk:
                                break
                            dst.write(chunk)
                            done += len(chunk)
                            p = int(done * 80 / total) if total else 10
                            report(p, f"FFmpeg… {done / 1024 / 1024:.1f} MiB")
            except Exception as exc:
                raise FFmpegError(f"FFmpeg download failed.\nURL: {url}\n{exc}") from exc

            report(82, "FFmpeg…")
            extracted = temp_dir / "ffmpeg_extracted"
            if archive_type == "zip":
                with zipfile.ZipFile(archive) as zf:
                    candidates = [n for n in zf.namelist()
                                  if Path(n).name.lower() in {"ffmpeg", "ffmpeg.exe"}]
                    if not candidates:
                        raise FFmpegError("The package holds no ffmpeg.")
                    candidates.sort(key=lambda n: ("/bin/" not in n.replace("\\", "/"), len(n)))
                    extracted.write_bytes(zf.read(candidates[0]))
            else:
                with tarfile.open(archive, "r:xz") as tf:
                    candidates = [m for m in tf.getmembers()
                                  if Path(m.name).name == "ffmpeg" and m.isfile()]
                    if not candidates:
                        raise FFmpegError("The package holds no ffmpeg.")
                    candidates.sort(key=lambda m: ("/bin/" not in m.name, len(m.name)))
                    src = tf.extractfile(candidates[0])
                    if src is None:
                        raise FFmpegError("ffmpeg could not be extracted.")
                    with extracted.open("wb") as dst:
                        shutil.copyfileobj(src, dst)

            destination = self.install_location()
            destination.parent.mkdir(parents=True, exist_ok=True)
            tmp = destination.with_name(destination.name + ".tmp")
            shutil.copy2(extracted, tmp)
            if _platform_key() != "windows":
                tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            os.replace(tmp, destination)
            report(100, str(destination))
            return str(destination)
